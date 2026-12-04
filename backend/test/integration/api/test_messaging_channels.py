"""频道管理、凭据边界与升级的真实 HTTP/PostgreSQL 验证。"""

import asyncio

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.api.dependencies.auth import get_db
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.channels import router
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions
from yuxi.migrations.messaging_channels import upgrade_messaging_channels
from yuxi.migrations.schema import create_schema_version_table, record_schema_version
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.services import inputs
from yuxi.modules.channels import dispatch
from yuxi.modules.channels.configuration import unseal
from yuxi.modules.channels.models import Channel, ChannelEvent
from yuxi.modules.channels.protocol import Incoming
from yuxi.modules.identity.models import Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
_BASE = "/api/channels"


@pytest_asyncio.fixture
async def environment(monkeypatch):
    """启动带真实登录验证的 HTTP 服务，并从隔离 PostgreSQL 6/3 执行升级。"""
    monkeypatch.setenv("JWT_SECRET_KEY", "test-messaging-channels-jwt-example-2026")
    monkeypatch.setenv("API_KEY_DERIVATION_SECRET", "test-messaging-channels-key-example-2026")
    schema, admin, engine, manager = await create_isolated_manager("pytest_channels")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    server = listener = task = None
    try:
        async with engine.begin() as conn:
            business, _ = load_models()
            tables = [table for table in business.sorted_tables if not table.name.startswith("messaging_channel")]
            await conn.run_sync(lambda sync: business.create_all(sync, tables=tables))
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 6)
        await record_schema_version(manager, "knowledge", 3)
        async with factory.begin() as db:
            department = Department(name="频道测试")
            db.add(department)
            await db.flush()
            users = [User(uid=uid, username=uid, password_hash="unused", department_id=department.id) for uid in ("alice", "bob")]
            db.add_all(users)
            db.add(Agent(slug="private-alice", name="私有智能体", backend_id="ChatbotAgent", share_config={}, created_by="alice"))
            await db.flush()
            headers = {
                user.uid: {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(user.id), 'auth_method': 'password'})}"}
                for user in users
            }
        await upgrade_messaging_channels(manager)
        await upgrade_messaging_channels(manager)
        assert await get_schema_versions(manager) == {"business": 7, "knowledge": 3}

        async def isolated_db():
            """认证与业务路由访问同一隔离事务。"""
            async with factory() as db:
                yield db

        app = FastAPI()
        app.add_exception_handler(DomainError, domain_error_handler)
        app.dependency_overrides[get_db] = isolated_db
        app.include_router(router, prefix="/api")
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
        listener = config.bind_socket()
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[listener]))
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}") as client:
            yield client, factory, headers, manager
    finally:
        if server:
            server.should_exit = True
        if task:
            await task
        if listener:
            listener.close()
        await drop_isolated_schema(schema, admin, engine)


async def test_channel_owner_credentials_and_enable(environment):
    """频道只对所有者可见，密文不回显，配置有效后才能连接。"""
    client, factory, users, manager = environment
    assert (await client.get(_BASE)).status_code == 401
    assert (await client.get(_BASE, headers=users["alice"])).json() == []
    secret = "a-platform-secret-that-must-not-leak"
    body = {
        "platform": "qq",
        "name": "实验机器人",
        "agent_id": "private-alice",
        "settings": {"app_id": "test-app"},
        "secrets": {"client_secret": secret},
    }
    assert (await client.post(_BASE, headers=users["bob"], json=body)).status_code == 404
    rejected = await client.post(_BASE, headers=users["alice"], json={**body, "unexpected": secret})
    assert rejected.status_code == 422
    assert secret not in rejected.text
    saved = await client.post(_BASE, headers=users["alice"], json=body)
    assert saved.status_code == 201, saved.text
    assert secret not in saved.text
    row = saved.json()
    assert row["status"] == "disabled"
    assert row["configured_secrets"] == ["client_secret"]
    address = f"{_BASE}/{row['id']}"
    assert (await client.get(_BASE, headers=users["bob"])).json() == []
    assert (await client.get(f"{address}/logs", headers=users["bob"])).status_code == 404
    assert (await client.patch(address, headers=users["bob"], json={"name": "Bob"})).status_code == 404
    diagnostic = await client.patch(address, headers=users["alice"], json={"enabled": True})
    assert diagnostic.status_code == 200, diagnostic.text
    enabled = await client.patch(
        address, headers=users["alice"], json={"enabled": True, "settings": {"allowed_user_ids": ["known-sender"]}}
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["status"] == "connecting"
    assert enabled.json()["configured_secrets"] == ["client_secret"]
    async with factory() as db:
        stored = await db.get(Channel, row["id"])
        assert stored.name == "实验机器人"
        assert secret not in stored.credentials
        assert unseal(stored.id, stored.credentials)["client_secret"] == secret
    logs = await client.get(f"{address}/logs", headers=users["alice"])
    assert logs.json()[-1]["message"] == "频道配置已保存"
    assert secret not in logs.text
    async with manager.async_engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM users")) == 2
    assert (await client.delete(address, headers=users["alice"])).status_code == 204
    async with factory() as db:
        assert await db.get(Channel, row["id"]) is None


async def test_worker_checks_source_and_claims_once(environment, monkeypatch):
    """拒绝非白名单消息，重发同一平台事件只执行一次命令。"""
    client, factory, users, _ = environment
    response = await client.post(
        _BASE,
        headers=users["alice"],
        json={
            "platform": "qq",
            "name": "范围验证",
            "agent_id": "private-alice",
            "enabled": True,
            "settings": {"app_id": "app", "allowed_chat_ids": ["room"], "allowed_user_ids": ["allowed"]},
            "secrets": {"client_secret": "mock"},
        },
    )
    assert response.status_code == 201, response.text
    async with factory() as db:
        channel = await db.get(Channel, response.json()["id"])
    monkeypatch.setattr(dispatch.pg_manager, "get_async_session_context", factory.begin)
    replies = []

    async def capture(message):
        """记录原平台会话收到的回复。"""
        replies.append(message)

    assert await dispatch.admit_message(channel, Incoming("other", "room", "stranger", "/new", capture)) is None
    assert replies == []
    accepted = Incoming("once", "room", "allowed", "/new", capture)
    reply = await dispatch.admit_message(channel, accepted)
    assert reply is not None
    await reply()
    assert await dispatch.admit_message(channel, accepted) is None
    assert replies == ["已新建对话。"]
    async with factory() as db:
        assert len((await db.scalars(select(ChannelEvent).where(ChannelEvent.channel_id == channel.id))).all()) == 1
    assert (await client.patch(f"{_BASE}/{channel.id}", headers=users["alice"], json={"enabled": False})).status_code == 200
    assert await dispatch.admit_message(channel, Incoming("after-disable", "room", "allowed", "/help", capture)) is None
    assert len(replies) == 1


async def test_text_intake_records_current_approval_and_per_bot_identity(environment, monkeypatch, tmp_path):
    """真实回读普通消息与回执，保证跨机器人事件隔离和审批降级。"""
    client, factory, users, _ = environment
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))

    async def isolated_context():
        """频道和智能体服务共用本用例的隔离 Schema。"""
        async with factory() as db:
            yield db
            await db.commit()

    async def test_snapshot(model, approval_mode, agent, backend, db):
        """以确定性模型标识构造冻结配置，测试不产生模型请求。"""
        return {"model": "mock/model", "tool_approval_mode": approval_mode}

    async def pause_worker(**_kwargs):
        """保留真实待消费输入，以便在工作调度之前独立回读。"""
        return True

    async def unexpected_reply(_text):
        """输入接收阶段不发送结果。"""
        pytest.fail("尚无已完成 Turn")

    from contextlib import asynccontextmanager

    monkeypatch.setattr(dispatch.pg_manager, "get_async_session_context", asynccontextmanager(isolated_context))
    monkeypatch.setattr(inputs, "resolve_agent_context_snapshot", test_snapshot)
    monkeypatch.setattr(inputs, "dispatch_next_input", pause_worker)
    channel_ids = []
    for name in ("机器人一", "机器人二"):
        response = await client.post(
            _BASE,
            headers=users["alice"],
            json={
                "platform": "qq",
                "name": name,
                "agent_id": "private-alice",
                "enabled": True,
                "approval_mode": "always_trust",
                "settings": {"app_id": "mock", "allowed_user_ids": ["sender"]},
                "secrets": {"client_secret": "mock"},
            },
        )
        assert response.status_code == 201, response.text
        channel_ids.append(response.json()["id"])
        async with factory() as db:
            channel = await db.get(Channel, channel_ids[-1])
        incoming = Incoming("same-event", "dm", "sender", "首次消息", unexpected_reply)
        assert await dispatch.admit_message(channel, incoming) is not None
        assert await dispatch.admit_message(channel, incoming) is None

    address = f"{_BASE}/{channel_ids[0]}"
    assert (await client.patch(address, headers=users["alice"], json={"approval_mode": None})).status_code == 200
    async with factory() as db:
        updated = await db.get(Channel, channel_ids[0])
    assert await dispatch.admit_message(updated, Incoming("next-event", "dm", "sender", "后续消息", unexpected_reply)) is not None

    async with factory() as db:
        rows = list(await db.scalars(select(AgentInput).where(AgentInput.uid == "alice")))
        assert len(rows) == 3
        assert len({row.thread_id for row in rows}) == 2
        assert all(row.source == "channel" and row.channel == "qq" for row in rows)
        latest = next(row for row in rows if row.messages[0]["content"][0]["text"] == "后续消息")
        assert latest.input_payload["context_snapshot"]["tool_approval_mode"] == "default"
        original = await db.scalar(select(Session).where(Session.thread_id == latest.thread_id))
        assert original.config_snapshot["tool_approval_mode"] == "always_trust"
