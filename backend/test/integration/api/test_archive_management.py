"""真实 HTTP、PostgreSQL 与文件系统验证归档管理。"""

from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from test.integration.api.test_workspace_deliverables_api import deliverables_env as deliverables_env
from test.integration.api.test_workspace_deliverables_api import publish
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.identity.models import APIKey, User, UserConfig
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.schedules import service as schedule_service
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.schedules.repository import ScheduledAgentRepository
from yuxi.modules.workspace.models import Deliverable, Project
from yuxi.modules.workspace.paths import global_user_data_dir, user_workspace_dir
from yuxi.shared.datetime import utc_now
from yuxi.workers import archives as archive_worker

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
BASE = "/api/archives"


async def seed_schedule(db, *, job_id: str, project_id: str = "scope-0", enabled: bool = True) -> ScheduledAgentJob:
    """写入独立测试库中的到期定时任务。"""
    job = ScheduledAgentJob(
        id=job_id,
        uid="alice",
        creation_request_id=job_id,
        creation_intent_hash="fixture",
        project_id=project_id,
        agent_slug="fixture-agent",
        name=f"任务 {job_id}",
        prompt="fixture",
        cron_expression="0 6 * * *",
        timezone="Asia/Shanghai",
        enabled=enabled,
        next_run_at=utc_now() - timedelta(hours=1),
    )
    db.add(job)
    return job


def target(entry):
    """从 HTTP 摘要提取操作用的原归档版本。"""
    return {key: entry[key] for key in ("kind", "id", "archived_at")}


async def test_archive_filters_batch_restore_and_auth(deliverables_env, monkeypatch):
    """生产归档入口与批量恢复共用真实状态并执行 Web 所有权。"""
    env = deliverables_env
    file = await publish(env, name="归档文档.md")
    app_file = await publish(env, scope=1, name="APP 文件.md")
    other_file = await publish(env, scope=2, name="其他人文件.md")
    async with env["db"]() as db:
        project = await db.get(Project, "scope-0")
        project.name = "演示项目"
        project.selection_status = "selectable"
        db.add(
            Session(
                thread_id="archive-chat",
                uid="alice",
                project_id="scope-0",
                agent_id="fixture-agent",
                title="归档对话",
                config_snapshot={"model": "fixture:chat", "tool_approval_mode": "default"},
            )
        )
        db.add(
            Session(
                thread_id="app-chat",
                uid="alice",
                project_id="scope-1",
                app_id="external-app",
                agent_id="fixture-agent",
                title="APP 对话",
                status="archived",
                archived_at=utc_now(),
            )
        )
        schedule = await seed_schedule(db, job_id="archive-schedule")
        paused = await seed_schedule(db, job_id="paused-schedule", enabled=False)
        await db.flush()
        for occurrence, thread in (("auto-pending", "unaccepted-thread"), ("auto-received", "scope-0")):
            db.add(
                ScheduledAgentRun(
                    id=occurrence,
                    job_id=schedule.id,
                    input_id=f"pending:{occurrence}",
                    thread_id=thread,
                    occurrence_key=occurrence,
                    scheduled_for=utc_now(),
                    project_id="scope-0",
                    agent_slug="fixture-agent",
                    session_title="fixture",
                    prompt="fixture",
                    tool_approval_mode="default",
                )
            )
        db.add(
            AgentInput(
                id="received-scheduled-input",
                thread_id="scope-0",
                uid="alice",
                agent_slug="fixture-agent",
                kind="follow_up",
                status="cancelled",
                cancelled_at=utc_now(),
                source="scheduled_agent",
                external_id="auto-received",
                messages=[],
            )
        )
        db.add(UserConfig(uid="alice", enable_memory=False))
        for private_file in (app_file, other_file):
            row = await db.get(Deliverable, private_file.id)
            row.archived_at = utc_now()
        await db.commit()

    client = env["client"]
    alice, bob = env["headers"]["alice"], env["headers"]["bob"]
    thread_url = "/api/v1/agents/sessions/archive-chat"
    assert (await client.post(f"{thread_url}/archive", headers=alice)).is_success
    assert (await client.post(f"/api/workspace/deliverables/{file.id}/archive", headers=alice)).is_success
    for job_id in (schedule.id, paused.id):
        assert (await client.post(f"/api/scheduled-tasks/{job_id}/archive", headers=bob)).status_code == 404
        assert (await client.post(f"/api/scheduled-tasks/{job_id}/archive", headers=alice)).is_success
    assert (await client.get("/api/scheduled-tasks", headers=alice)).json()["jobs"] == []
    assert (
        await client.post(f"/api/scheduled-tasks/{schedule.id}/run-now", headers=alice, json={"request_id": "archived-fixture"})
    ).status_code == 404
    async with env["db"]() as db:
        assert await ScheduledAgentRepository(db).claim_due_job(now=utc_now()) is None

    response = await client.get(BASE, headers=alice)
    assert response.status_code == 200, response.text
    payload = response.json()
    entries = {item["id"]: item for item in payload["items"]}
    assert entries.keys() == {"archive-chat", schedule.id, paused.id, file.id}
    assert entries[file.id]["title"] == "归档文档.md"
    assert all(item["project_id"] == "scope-0" and item["created_at"] for item in entries.values())
    assert payload["projects"] == [{"id": "scope-0", "name": "演示项目", "deleted": False}]
    filtered = await client.get(BASE, headers=alice, params={"project_id": "scope-0", "kind": "deliverable", "query": "文档"})
    assert filtered.json()["items"] == [entries[file.id]]
    assert (await client.get(BASE, headers=alice, params={"project_id": "scope-2"})).json()["items"] == []
    assert (await client.get(BASE)).status_code == 401

    secret, key_hash, key_prefix = AuthUtils.generate_api_key()
    async with env["db"]() as db:
        user = await db.scalar(select(User).where(User.uid == "alice"))
        db.add(
            APIKey(
                key_hash=key_hash,
                key_prefix=key_prefix,
                name="fixture",
                access_level="full",
                app_id="external-app",
                user_id=user.id,
                department_id=user.department_id,
                created_by="alice",
            )
        )
        await db.commit()
    assert (await client.get(BASE, headers={"Authorization": f"Bearer {secret}"})).status_code == 403
    scoped_denial = await client.post(f"{BASE}/actions", headers=bob, json={"operation": "delete", "targets": [target(entries[file.id])]})
    assert scoped_denial.json()["changed"] == 0 and len(scoped_denial.json()["failures"]) == 1
    assert (await client.put(f"{BASE}/retention", headers=alice, json={"days": 14})).json() == {"days": 14}
    for invalid in (0, -1, 1.5, "7", 36501):
        assert (await client.put(f"{BASE}/retention", headers=alice, json={"days": invalid})).status_code == 422
    assert (await client.get(f"{BASE}/retention", headers=bob)).json() == {"days": None}

    restored = await client.post(
        f"{BASE}/actions", headers=alice, json={"operation": "restore", "targets": [target(item) for item in entries.values()]}
    )
    assert restored.json() == {"changed": 4, "failures": []}
    assert (await client.get(BASE, headers=alice)).json()["items"] == []
    assert (await client.get(thread_url, headers=alice)).json()["yuxi"]["archived"] is False
    jobs = (await client.get("/api/scheduled-tasks", headers=alice)).json()["jobs"]
    assert {job["id"]: job["enabled"] for job in jobs} == {schedule.id: True, paused.id: False}

    @asynccontextmanager
    async def schedule_session():
        """模拟 worker 进程取得同一隔离数据库的会话。"""
        async with env["db"]() as db:
            yield db
            await db.commit()

    monkeypatch.setattr(schedule_service, "pg_manager", SimpleNamespace(get_async_session_context=schedule_session))
    assert (await schedule_service.dispatch_scheduled_run(scheduled_run_id="auto-pending"))["status"] == "cancelled"
    assert (await schedule_service.dispatch_scheduled_run(scheduled_run_id="auto-received"))["status"] == "submitted"
    assert (await client.get(f"/api/workspace/deliverables/{file.id}/download", headers=alice)).content == b"# Original report\n"
    assert (await client.post(f"/api/workspace/deliverables/{file.id}/archive", headers=alice)).is_success
    stale = await client.post(f"{BASE}/actions", headers=alice, json={"operation": "delete", "targets": [target(entries[file.id])]})
    assert stale.json()["changed"] == 0 and len(stale.json()["failures"]) == 1
    async with env["db"]() as db:
        restored_job = await db.get(ScheduledAgentJob, schedule.id)
        assert restored_job.next_run_at > utc_now()
        assert (await db.scalar(select(UserConfig).where(UserConfig.uid == "alice"))).enable_memory is False
        assert await db.scalar(select(Session.thread_id).where(Session.thread_id == "unaccepted-thread")) is None


async def test_archive_worker_retention_and_file_reclaim(deliverables_env, monkeypatch):
    """同一清理周期按归档而非创建时间判定，保留原文件与永久归档。"""
    env = deliverables_env
    now = utc_now()
    old = await publish(env, name="old.md")
    recent = await publish(env, name="recent.md", operation="recent")
    retained = await publish(env, name="retained.md", scope=2)
    manual = await publish(env, name="manual.md", operation="manual")
    async with env["db"]() as db:
        for item, days in ((old, 7), (recent, 6), (retained, 20), (manual, 1)):
            row = await db.get(Deliverable, item.id)
            row.archived_at = now - timedelta(days=days)
            row.archive_id = uuid4()
        db.add(
            Session(
                thread_id="old-chat",
                uid="alice",
                project_id="scope-0",
                agent_id="fixture-agent",
                status="archived",
                archived_at=now - timedelta(days=8),
            )
        )
        db.add(
            Session(
                thread_id="archive-parent",
                uid="alice",
                project_id="scope-0",
                agent_id="fixture-agent",
                status="archived",
                archived_at=now - timedelta(days=9),
            )
        )
        await db.flush()
        db.add(
            Session(
                thread_id="newer-child",
                uid="alice",
                project_id="scope-0",
                agent_id="fixture-agent",
                status="archived",
                archived_at=now - timedelta(days=2),
                tree_root_thread_id="archive-parent",
                parent_thread_id="archive-parent",
                cooperation_path="/root/child",
                cooperation_name="child",
            )
        )
        archived_job = await seed_schedule(db, job_id="old-scheduled")
        archived_job.archived_at = now - timedelta(days=8)
        await db.commit()

    client, alice = env["client"], env["headers"]["alice"]
    assert (await client.get(f"{BASE}/retention", headers=alice)).json() == {"days": None}
    assert (await client.put(f"{BASE}/retention", headers=alice, json={"days": 7})).json() == {"days": 7}
    before = (await client.get(BASE, headers=alice)).json()["items"]
    manual_target = next(item for item in before if item["id"] == manual.id)
    assert (
        await client.post(f"{BASE}/actions", headers=alice, json={"operation": "delete", "targets": [target(manual_target)]})
    ).json() == {"changed": 1, "failures": []}
    assert (await client.get(f"/api/workspace/deliverables/{manual.id}/content", headers=alice)).status_code == 404

    @asynccontextmanager
    async def archive_session():
        """让真实 Worker 入口只访问本次测试事务。"""
        async with env["db"]() as db:
            yield db
            await db.commit()

    monkeypatch.setattr(archive_worker, "pg_manager", SimpleNamespace(get_async_session_context=archive_session))
    monkeypatch.setattr(archive_worker, "utc_now", lambda: now)
    await archive_worker.cleanup_archives({})
    await archive_worker.cleanup_archives({})

    after = (await client.get(BASE, headers=alice)).json()["items"]
    assert {entry["id"] for entry in after} == {recent.id, "archive-parent", "newer-child"}
    for item in (old, manual):
        saved_path = global_user_data_dir("alice").joinpath(*PurePosixPath(item.saved_path).parts[1:])
        assert not saved_path.exists()
        assert (user_workspace_dir("alice") / "projects/20261116/000000" / item.name).read_bytes() == b"# Original report\n"
        assert (await client.get(f"/api/workspace/deliverables/{item.id}/download", headers=alice)).status_code == 404
    assert (await client.get(BASE, headers=env["headers"]["bob"])).json()["items"][0]["id"] == retained.id
    assert (await client.get("/api/v1/agents/sessions/old-chat", headers=alice)).status_code == 404
    async with env["db"]() as db:
        assert (await db.get(ScheduledAgentJob, archived_job.id)).deleted_at is not None
        for item in (old, manual):
            assert (await db.get(Deliverable, item.id)).saved_path is None


async def test_thread_delete_and_project_restore_respect_ownership_and_locks(deliverables_env):
    """有活跃协作工作时不能删除，对已删除项目的归档保留可见性。"""
    env = deliverables_env
    now = utc_now()
    async with env["db"]() as db:
        db.add(
            Session(thread_id="root-chat", uid="alice", project_id="scope-0", agent_id="fixture-agent", status="archived", archived_at=now)
        )
        await db.flush()
        db.add(
            Session(
                thread_id="member-chat",
                uid="alice",
                project_id="scope-0",
                agent_id="fixture-agent",
                tree_root_thread_id="root-chat",
                parent_thread_id="root-chat",
                cooperation_name="member",
                cooperation_path="/root/member",
            )
        )
        await db.flush()
        db.add(AgentTurn(id="member-turn", thread_id="member-chat", uid="alice", status="running"))
        await db.commit()

    client, alice = env["client"], env["headers"]["alice"]
    entry = (await client.get(BASE, headers=alice)).json()["items"][0]
    rejected = await client.post(f"{BASE}/actions", headers=alice, json={"operation": "delete", "targets": [target(entry)]})
    assert rejected.json()["changed"] == 0 and "未完成" in rejected.json()["failures"][0]["message"]
    async with env["db"]() as db:
        project = await db.get(Project, "scope-0")
        project.name = "历史项目"
        project.status = "deleted"
        turn = await db.get(AgentTurn, "member-turn")
        turn.status = "cancelled"
        member = await db.scalar(select(Session).where(Session.thread_id == "member-chat"))
        member.status = "archived"
        member.archived_at = now - timedelta(hours=1)
        await db.commit()

    restored = await client.post(f"{BASE}/actions", headers=alice, json={"operation": "restore", "targets": [target(entry)]})
    assert restored.json()["changed"] == 0 and "原项目已删除" in restored.json()["failures"][0]["message"]
    payload = (await client.get(BASE, headers=alice)).json()
    assert payload["projects"] == [{"id": "scope-0", "name": "历史项目", "deleted": True}]
    deleted = await client.post(
        f"{BASE}/actions", headers=alice, json={"operation": "delete", "targets": [target(item) for item in payload["items"]]}
    )
    assert deleted.json() == {"changed": 2, "failures": []}
    assert (await client.get("/api/v1/agents/sessions/member-chat", headers=alice)).status_code == 404
    async with env["db"]() as db:
        statuses = (
            await db.execute(select(Session.thread_id, Session.status).where(Session.thread_id.in_(["root-chat", "member-chat"])))
        ).all()
        assert dict(statuses) == {"root-chat": "deleted", "member-chat": "deleted"}
