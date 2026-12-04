"""由 Worker 托管的频道连接、重连及观察状态。"""

import asyncio

import aiohttp
from sqlalchemy import text

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.channels.configuration import append_log, unseal
from yuxi.modules.channels.dispatch import Reply, admit_message
from yuxi.modules.channels.models import Channel
from yuxi.modules.channels.protocol import Incoming
from yuxi.modules.channels.repository import list_enabled, live_channel
from yuxi.modules.channels.services import load_adapter
from yuxi.shared.datetime import utc_now

_RECONCILE_SECONDS = 5
_LEADER_LOCK = 813975211


async def supervise_channels() -> None:
    """跨 Worker 竞争频道连接所有权。"""
    while True:
        try:
            async with pg_manager.async_engine.connect() as connection:
                leader = await connection.scalar(text("SELECT pg_try_advisory_lock(:lock)"), {"lock": _LEADER_LOCK})
                if leader:
                    try:
                        await connection.commit()
                        await reconcile_channels(connection)
                    finally:
                        try:
                            await connection.rollback()
                            await connection.execute(text("SELECT pg_advisory_unlock(:lock)"), {"lock": _LEADER_LOCK})
                            await connection.commit()
                        except BaseException:
                            await connection.invalidate()
                            raise
        except Exception as exc:
            logger.warning("Channel reconciliation unavailable: error_type={}", type(exc).__name__)
        await asyncio.sleep(_RECONCILE_SECONDS)


async def reconcile_channels(connection) -> None:
    """为当前启用版本装配连接，并在离开时关闭全部运行任务。"""
    tasks: dict[str, tuple[int, asyncio.Task]] = {}
    try:
        while True:
            # 确保持有 advisory lock 的连接仍然可用，再维护外部连接。
            await connection.execute(text("SELECT 1"))
            await connection.commit()
            async with pg_manager.get_async_session_context() as db:
                channels = {row.id: row for row in await list_enabled(db)}
            for channel_id, (revision, task) in list(tasks.items()):
                row = channels.get(channel_id)
                if row is None or row.revision != revision or task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    del tasks[channel_id]
            for row in channels.values():
                if row.id not in tasks:
                    tasks[row.id] = (row.revision, asyncio.create_task(run_channel(row)))
                else:
                    await refresh_observation(row)
            await asyncio.sleep(_RECONCILE_SECONDS)
    finally:
        remaining = [task for _, task in tasks.values()]
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)


async def run_channel(channel: Channel) -> None:
    """维护一个配置版本的持久连接，按平台限速退避重连。"""
    delay = 2
    adapter = load_adapter(channel.platform)
    config = {**channel.settings, **unseal(channel.id, channel.credentials)}
    replies: set[asyncio.Task] = set()

    async def on_ready() -> None:
        """只在平台认证成功后发布已连接状态。"""
        nonlocal delay
        delay = 2
        await publish_observation(channel, "connected", "平台连接成功")

    async def on_message(incoming: Incoming) -> None:
        """平台事件确认前持久接收 Input，模型执行与回复由独立任务等待。"""
        if len(replies) >= 64:
            await publish_observation(channel, None, "频道待回复消息已达上限")
            raise RuntimeError("频道接收容量不足")
        reply = await admit_message(channel, incoming)
        if reply is not None:
            task = asyncio.create_task(run_reply(channel, reply))
            replies.add(task)
            task.add_done_callback(replies.discard)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60, connect=12), trace_configs=[redirect_guard()]) as http:
        try:
            while True:
                try:
                    await adapter.listen(http, config, on_message, on_ready)
                    raise ConnectionError("平台关闭了连接")
                except Exception as exc:
                    await publish_observation(channel, "error", f"连接断开或失败（{type(exc).__name__}）")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
        finally:
            pending = list(replies)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


async def run_reply(channel: Channel, reply: Reply) -> None:
    """持久接收之后异步返回结果，短暂连接重建时继续等待。"""
    try:
        await reply()
    except Exception as exc:
        try:
            await publish_observation(channel, None, f"消息回复失败（{type(exc).__name__}）")
        except Exception:
            logger.warning("Channel reply observation unavailable: platform={}", channel.platform)


async def publish_observation(channel: Channel, status: str | None, message: str) -> None:
    """仅修改当前版本的运行状态并记录脱敏日志。"""
    async with pg_manager.get_async_session_context() as db:
        row = await live_channel(db, channel.id, channel.revision, lock=True)
        if row is None:
            return
        if status:
            row.status = status
            row.last_error = message if status == "error" else None
            row.observed_at = utc_now()
        append_log(row, "error" if status != "connected" else "info", message)


async def refresh_observation(channel: Channel) -> None:
    """续报由当前连接任务持有的连接状态。"""
    if channel.status != "connected":
        return
    async with pg_manager.get_async_session_context() as db:
        row = await live_channel(db, channel.id, channel.revision, lock=True)
        if row is not None and row.status == "connected":
            row.observed_at = utc_now()


def redirect_guard() -> aiohttp.TraceConfig:
    """拒绝 WebSocket 握手透明跳转到未验证的地址。"""
    trace = aiohttp.TraceConfig()

    async def reject_redirect(*_args) -> None:
        """中止非固定目标的重定向。"""
        raise aiohttp.ClientConnectionError("频道连接不允许重定向")

    trace.on_request_redirect.append(reject_redirect)
    return trace
