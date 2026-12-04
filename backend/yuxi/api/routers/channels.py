"""智枢 Web 频道管理接口。"""

import uuid

from fastapi import APIRouter, Depends, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.api.dependencies.auth import get_db, get_required_web_user
from yuxi.modules.channels.configuration import ChannelCreate, ChannelPatch, channel_view, reset_connection
from yuxi.modules.channels.models import Channel
from yuxi.modules.channels.repository import list_owned, require_owned
from yuxi.modules.channels.services import begin_registration, delete_owned_channel, read_registration, require_registration, save_channel
from yuxi.modules.identity.models import User
from yuxi.shared.errors import StateConflictError


class ChannelRoute(APIRoute):
    """所有频道表单校验错误都省略可能包含凭据的原始值。"""

    def get_route_handler(self):
        """包装平台配置接口的请求校验异常。"""
        handler = super().get_route_handler()

        async def validate(request):
            """保留可展示的错误语义，避免反射原始请求。"""
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse(status_code=422, content={"detail": "频道参数无效"})

        return validate


router = APIRouter(prefix="/channels", tags=["channels"], route_class=ChannelRoute)


@router.get("")
async def get_channels(user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """返回个人机器人配置与已观测的连接状态。"""
    return [channel_view(row) for row in await list_owned(db, user.uid)]


@router.post("", status_code=201)
async def create_channel(payload: ChannelCreate, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """创建个人机器人配置。"""
    row = Channel(
        id=str(uuid.uuid4()), uid=user.uid, platform=payload.platform, enabled=False, settings={}, logs=[], revision=0, binding_revision=0
    )
    view = channel_view(await save_channel(db, user, row, payload))
    await db.commit()
    return view


@router.patch("/{channel_id}")
async def patch_channel(
    channel_id: str, payload: ChannelPatch, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)
):
    """保存配置、绑定并启停机器人。"""
    row = await require_owned(db, user.uid, channel_id, lock=True)
    view = channel_view(await save_channel(db, user, row, payload))
    await db.commit()
    return view


@router.delete("/{channel_id}", status_code=204)
async def delete_channel(channel_id: str, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """移除机器人配置。"""
    await delete_owned_channel(db, user.uid, channel_id)
    return Response(status_code=204)


@router.post("/{channel_id}/reconnect")
async def reconnect_channel(channel_id: str, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """请求 Worker 重连已启用的机器人。"""
    row = await require_owned(db, user.uid, channel_id, lock=True)
    if not row.enabled:
        raise StateConflictError("请先启用频道")
    reset_connection(row, "已请求重连")
    view = channel_view(row)
    await db.commit()
    return view


@router.get("/{channel_id}/logs")
async def get_channel_logs(channel_id: str, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """读取当前账户的频道诊断日志。"""
    row = await require_owned(db, user.uid, channel_id)
    return row.logs


@router.post("/{channel_id}/registration")
async def start_channel_registration(
    channel_id: str, response: Response, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)
):
    """申请平台扫码授权。"""
    response.headers["Cache-Control"] = "no-store"
    view = await begin_registration(db, user.uid, channel_id)
    await db.commit()
    return view


@router.get("/{channel_id}/registration")
async def get_channel_registration(
    channel_id: str,
    response: Response,
    request_id: str | None = None,
    user: User = Depends(get_required_web_user),
    db: AsyncSession = Depends(get_db),
):
    """读取并推进指定轮次的扫码授权。"""
    response.headers["Cache-Control"] = "no-store"
    view = await read_registration(db, user.uid, channel_id, request_id)
    await db.commit()
    return view


@router.delete("/{channel_id}/registration", status_code=204)
async def cancel_channel_registration(
    channel_id: str, request_id: str | None = None, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)
):
    """取消未确认的扫码授权。"""
    row = await require_owned(db, user.uid, channel_id, lock=True)
    if row.registration and require_registration(row, request_id)["status"] != "confirmed":
        row.registration = None
    await db.commit()
    return Response(status_code=204)
