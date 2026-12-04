"""以当前用户的资源权限管理频道，协调平台扫码授权。"""

import uuid
from datetime import timedelta
from importlib import import_module

import aiohttp
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.channels.configuration import (
    REQUIRED_FIELDS,
    SECRET_FIELDS,
    TEXT_FIELDS,
    ChannelPatch,
    normalize_settings,
    reset_connection,
    seal,
    unseal,
)
from yuxi.modules.channels.models import Channel
from yuxi.modules.channels.repository import require_owned
from yuxi.modules.identity.models import User
from yuxi.modules.workspace.repositories.projects import ProjectRepository
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, ResourceNotFoundError, StateConflictError, UpstreamError


async def save_channel(db: AsyncSession, user: User, row: Channel, payload: ChannelPatch) -> Channel:
    """校验并保存当前频道配置与资源绑定。"""
    fields = payload.model_fields_set
    old_binding = (row.agent_id, row.project_id)
    for field in ("agent_id", "project_id", "approval_mode"):
        if field in fields:
            setattr(row, field, getattr(payload, field) or None)
    if payload.name is not None:
        row.name = payload.name
    if payload.enabled is not None:
        row.enabled = payload.enabled
    row.settings = {**row.settings, **normalize_settings(row.platform, payload.settings)}
    credentials = unseal(row.id, row.credentials)
    for key, secret in payload.secrets.items():
        if key not in SECRET_FIELDS[row.platform]:
            raise InvalidInputError("频道凭据字段不受支持")
        if secret is None:
            credentials.pop(key, None)
            continue
        value = secret.get_secret_value().strip()
        if not value or len(value) > 2048:
            raise InvalidInputError("频道凭据长度无效")
        credentials[key] = value
    if payload.secrets:
        row.credentials = seal(row.id, credentials) if credentials else None
    if row.enabled or old_binding != (row.agent_id, row.project_id):
        await validate_binding(db, user, row)
    if row.enabled:
        if not row.agent_id or not all({**row.settings, **credentials}.get(field) for field in REQUIRED_FIELDS[row.platform]):
            raise InvalidInputError("启用频道前请绑定智能体并填写所需凭据")
    if old_binding != (row.agent_id, row.project_id):
        row.binding_revision += 1
    if payload.secrets or TEXT_FIELDS[row.platform] & payload.settings.keys():
        row.registration = None
    reset_connection(row, "频道配置已保存")
    db.add(row)
    await db.flush()
    return row


async def validate_binding(db: AsyncSession, user: User, row: Channel) -> None:
    """确认智能体仍对频道所有者可见，项目属于当前所有者且处于启用状态。"""
    if row.agent_id and not await AgentRepository(db).get_visible_by_slug(slug=row.agent_id, user=user):
        raise ResourceNotFoundError("智能体不存在或不可访问")
    if row.project_id:
        project = await ProjectRepository(db).get_for_user(row.project_id, user.uid)
        if project is None or project.status != "active":
            raise ResourceNotFoundError("项目不存在或不可访问")


async def delete_owned_channel(db: AsyncSession, uid: str, channel_id: str) -> None:
    """按所有者删除频道及其绑定和外部事件。"""
    await db.delete(await require_owned(db, uid, channel_id, lock=True))
    await db.commit()


def load_adapter(platform: str):
    """按受控平台名装配协议适配器。"""
    if platform not in TEXT_FIELDS:
        raise InvalidInputError("不支持的频道平台")
    return import_module(f"yuxi.modules.channels.adapters.{platform}")


async def begin_registration(db: AsyncSession, uid: str, channel_id: str) -> dict:
    """向平台申请新的扫码授权，配置修改期间不发布过时授权。"""
    row = await require_owned(db, uid, channel_id)
    revision = row.revision
    adapter = load_adapter(row.platform)
    if not hasattr(adapter, "start_registration"):
        raise InvalidInputError("当前平台使用手动凭据配置")
    settings = dict(row.settings)
    await db.rollback()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as http:
            qr_url, private = await adapter.start_registration(http, settings)
    except Exception as exc:
        raise UpstreamError(f"获取平台授权码失败（{type(exc).__name__}）") from None
    row = await require_owned(db, uid, channel_id, lock=True)
    if row.revision != revision:
        raise StateConflictError("频道配置已变化，请重新扫码")
    registration = {
        "request_id": str(uuid.uuid4()),
        "status": "pending",
        "qr_url": qr_url,
        "expires_at": (utc_now() + timedelta(minutes=5)).isoformat(),
        "private": private,
    }
    row.registration = seal(channel_id, registration)
    return registration_view(registration)


async def read_registration(db: AsyncSession, uid: str, channel_id: str, request_id: str | None) -> dict:
    """轮询平台授权，只有仍有效的扫码请求可以发布凭据。"""
    row = await require_owned(db, uid, channel_id)
    registration = require_registration(row, request_id)
    if registration["status"] in {"confirmed", "expired"}:
        return registration_view(registration)
    adapter = load_adapter(row.platform)
    revision = row.revision
    await db.rollback()
    patch = {}
    if registration["expires_at"] <= utc_now().isoformat():
        status = "expired"
    else:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as http:
                status, patch = await adapter.poll_registration(http, registration["private"])
        except Exception as exc:
            raise UpstreamError(f"查询平台授权状态失败（{type(exc).__name__}）") from None
    row = await require_owned(db, uid, channel_id, lock=True)
    current = require_registration(row, registration["request_id"])
    if current["status"] in {"confirmed", "expired"}:
        return registration_view(current)
    if row.revision != revision:
        raise StateConflictError("频道配置已变化，请重新扫码")
    current["status"] = "scanned" if status == "pending" and current["status"] == "scanned" else status
    if status == "confirmed":
        public_patch = {key: value for key, value in patch.items() if key in TEXT_FIELDS[row.platform]}
        private_patch = {key: value for key, value in patch.items() if key not in public_patch}
        row.settings = {**row.settings, **normalize_settings(row.platform, public_patch)}
        row.credentials = seal(channel_id, {**unseal(channel_id, row.credentials), **private_patch})
        reset_connection(row, "平台扫码授权已完成")
    if status in {"confirmed", "expired"}:
        current["private"] = {}
        current["qr_url"] = None
    else:
        current["private"] = registration["private"]
    row.registration = seal(channel_id, current)
    return registration_view(current)


def require_registration(row: Channel, request_id: str | None) -> dict:
    """按频道和请求 ID 验证待管理的扫码授权。"""
    registration = unseal(row.id, row.registration)
    if not registration or (request_id is not None and registration["request_id"] != request_id):
        raise ResourceNotFoundError("扫码授权不存在或已被替换")
    return registration


def registration_view(registration: dict) -> dict:
    """省略平台查询凭据，仅返回二维码和进度。"""
    return {key: registration[key] for key in ("request_id", "status", "qr_url", "expires_at")}
