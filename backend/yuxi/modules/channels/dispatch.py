"""将已认证的外部消息提交到智枢的会话生命周期。"""

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable
from functools import partial

from sqlalchemy import select

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.input_messages import build_chat_input_message_from_openai_content, normalize_image_contents
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.attachments import upload_draft_file
from yuxi.modules.agents.services.compression import compress_thread_context
from yuxi.modules.agents.services.input_config import resolve_agent_run_tool_approval_mode
from yuxi.modules.agents.services.inputs import accept_message, create_thread, get_input_snapshot, thread_id_for_creation
from yuxi.modules.agents.services.transport import list_run_stream_events
from yuxi.modules.agents.services.turns import get_turn_snapshot
from yuxi.modules.channels.configuration import SECRET_FIELDS, unseal
from yuxi.modules.channels.models import Channel, ChannelEvent
from yuxi.modules.channels.protocol import Incoming, IncomingFile, source_allowed
from yuxi.modules.channels.repository import claim_event, conversation_generation, live_channel
from yuxi.modules.channels.services import validate_binding
from yuxi.modules.identity.models import User
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.repositories.deliverables import DeliverableRepository
from yuxi.shared.errors import DomainError, PermissionDeniedError

_MAX_CHANNEL_FILE_BYTES = 5 * 1024 * 1024
_TOKEN = re.compile(
    r"\b(?:yxkey_[0-9a-f]{48}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{12,})\b"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"
)
_OPEN_PREVIEW_TOKEN = re.compile(r"\b(?:sk-|yxkey_|gh[pousr]_|eyJ)[A-Za-z0-9_.-]*$")
_PRIVATE_KEY_START = "-----BEGIN "
Reply = Callable[[], Awaitable[None]]


async def admit_message(channel: Channel, incoming: Incoming) -> Reply | None:
    """持久接收允许的消息，返回可独立执行且绑定到原会话的回复。"""
    if not incoming.message_id or not incoming.chat_id or not incoming.sender_id:
        return
    query = incoming.text.strip()
    if not query and not incoming.images and not incoming.files:
        return
    scope = ActorScope(uid=channel.uid, app_id=None)
    event_key = hashlib.sha256(incoming.message_id.encode()).hexdigest()
    conversation = incoming.conversation_id or incoming.chat_id
    chat_key = hashlib.sha256(conversation.encode()).hexdigest()
    async with pg_manager.get_async_session_context() as db:
        current = await live_channel(db, channel.id, channel.revision, lock=True)
        if current is None or (query != "/whoami" and not source_allowed(current.settings, incoming.chat_id, incoming.sender_id)):
            return
        file_ids = []
        if incoming.files and query not in {"/whoami", "/help", "/new", "/compact"}:
            await validate_current_owner(db, current)
            # 草稿上传拥有自己的提交边界。上传后重新取得频道锁并复核配置。
            if await db.get(ChannelEvent, (current.id, event_key)) is not None:
                return
            await db.commit()
            for attachment in incoming.files[:10]:
                file = await upload_draft_file(
                    file_content=attachment.content,
                    filename=attachment.name,
                    content_type=attachment.mime_type,
                    scope=scope,
                    db=db,
                )
                file_ids.append(file["id"])
            current = await live_channel(db, channel.id, channel.revision, lock=True)
            if current is None or not source_allowed(current.settings, incoming.chat_id, incoming.sender_id):
                return
        if not await claim_event(db, current.id, event_key):
            return
        if query == "/whoami":
            await db.commit()
            return partial(reply_if_live, channel, incoming, f"会话 ID：{incoming.chat_id}\n用户 ID：{incoming.sender_id}")
        await validate_current_owner(db, current)
        if query == "/help":
            await db.commit()
            return partial(
                reply_if_live, channel, incoming, "/new 新建对话\n/compact 压缩当前对话\n/whoami 查看会话与用户 ID\n/help 查看命令"
            )
        generation = await conversation_generation(db, current.id, chat_key, reset=query == "/new")
        if query == "/new":
            await db.commit()
            return partial(reply_if_live, channel, incoming, "已新建对话。")

        thread_key = f"channel:{current.id}:{current.binding_revision}:{chat_key}:{generation}"
        thread_id = thread_id_for_creation(scope, thread_key)
        session = await SessionRepository(db).get_session_by_thread_id(thread_id)
        if query == "/compact":
            await db.commit()
            if not session or session.status != "active":
                return partial(reply_if_live, channel, incoming, "当前会话还没有对话。")
            return partial(compress_and_reply, channel, incoming, thread_id)
        if session is not None and session.status != "active":
            generation = await conversation_generation(db, current.id, chat_key, reset=True)
            thread_key = f"channel:{current.id}:{current.binding_revision}:{chat_key}:{generation}"
            thread_id = thread_id_for_creation(scope, thread_key)
            session = None

        try:
            parts = [{"type": "text", "text": query or ("请查看所附文件。" if file_ids else "")}]
            for image in normalize_image_contents(list(incoming.images)):
                url = image if image.startswith("data:image/") else f"data:image/jpeg;base64,{image}"
                parts.append({"type": "image_url", "image_url": {"url": url}})
            messages = [build_chat_input_message_from_openai_content(parts)]
            event_idempotency_key = f"channel-message:{current.id}:{event_key}"
            approval_mode = resolve_agent_run_tool_approval_mode(current.approval_mode)
            if session is None:
                # 首条 Input 及事件领取随新会话在同一事务中提交。
                accepted = await create_thread(
                    db=db,
                    scope=scope,
                    agent_slug=current.agent_id,
                    thread_id=thread_id,
                    idempotency_key=event_idempotency_key,
                    project_id=current.project_id,
                    title=current.name,
                    messages=messages,
                    attachment_file_ids=file_ids,
                    tool_approval_mode=approval_mode,
                    source="channel",
                    channel=current.platform,
                    external_id=event_key,
                )
            else:
                accepted = await accept_message(
                    db=db,
                    scope=scope,
                    thread_id=thread_id,
                    idempotency_key=event_idempotency_key,
                    mode="follow_up",
                    messages=messages,
                    attachment_file_ids=file_ids,
                    tool_approval_mode=approval_mode,
                    source="channel",
                    channel=current.platform,
                    external_id=event_key,
                )
        except DomainError:
            await db.rollback()
            return partial(reply_if_live, channel, incoming, "消息暂时无法提交。请在智枢查看智能体或待处理的交互。")

    return partial(wait_for_reply, channel, incoming, scope, thread_id, accepted["input_id"])


async def compress_and_reply(channel: Channel, incoming: Incoming, thread_id: str) -> None:
    """由智枢现有会话用例压缩上下文，再通过原平台确认。"""
    text = "已处理当前对话的上下文压缩。"
    try:
        async with pg_manager.get_async_session_context() as db:
            current = await live_channel(db, channel.id, channel.revision)
            if current is None:
                return
            user = await validate_current_owner(db, current)
            await compress_thread_context(thread_id=thread_id, current_user=user, db=db)
    except DomainError:
        text = "当前对话暂时无法压缩。"
    await reply_if_live(channel, incoming, text)


async def reply_if_live(channel: Channel, incoming: Incoming, text: str) -> None:
    """发送前复核频道启用状态，避免向已撤销的连接发布结果。"""
    await send_if_live(channel, incoming.reply, text)


async def send_if_live(channel: Channel, send: Callable[[str], Awaitable[None]], text: str, *, preview: bool = False) -> None:
    """给平台发送已脱敏的文本或预览，发送前复核配置。"""
    async with pg_manager.get_async_session_context() as db:
        row = await live_channel(db, channel.id, channel.revision)
        if row is None:
            return
        credentials = unseal(row.id, row.credentials)
        secrets = [credentials.get(key) for key in SECRET_FIELDS[row.platform]]
    sanitized = redact_reply(text, secrets, preview=preview)
    if sanitized.strip():
        await send(sanitized)


def redact_reply(text: str, secrets: list[str | None], *, preview: bool = False) -> str:
    """遮盖已知频道凭据和具有明确格式的令牌。"""
    known = sorted({value for value in secrets if value and len(value) >= 8}, key=len, reverse=True)
    for secret in known:
        text = text.replace(secret, "[已隐藏]")
    text = _TOKEN.sub("[已隐藏]", text)
    if preview:
        if _PRIVATE_KEY_START in text:
            text = text.split(_PRIVATE_KEY_START, 1)[0]
        text = _OPEN_PREVIEW_TOKEN.sub("", text)
        # 凭据可能被分到两轮增量，尾部与已知凭据前缀匹配的内容先不发布。
        prefixes = [*known, "sk-", "yxkey_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "eyJ", _PRIVATE_KEY_START]
        for secret in prefixes:
            for size in range(min(len(secret) - 1, len(text)), 0, -1):
                if text.endswith(secret[:size]):
                    text = text[:-size]
                    break
    return text


async def wait_for_reply(channel: Channel, incoming: Incoming, scope: ActorScope, thread_id: str, input_id: str) -> None:
    """从 Input 消费归属进入对应 Turn，等待最终结果或人工交互。"""
    notified_wait = False
    progress_run = None
    progress_cursor = "0-0"
    progress_text = ""
    preview_enabled = incoming.progress is not None
    if incoming.typing:
        await update_typing(incoming, True)
    try:
        async with asyncio.timeout(600):
            while True:
                text = None
                deliverables = []
                waiting = False
                running_turn = None
                async with pg_manager.get_async_session_context() as db:
                    if await live_channel(db, channel.id, channel.revision) is None:
                        return
                    source = await get_input_snapshot(db=db, scope=scope, thread_id=thread_id, input_id=input_id)
                    if source["turn_id"]:
                        turn = await get_turn_snapshot(db=db, scope=scope, thread_id=thread_id, turn_id=source["turn_id"])
                        if turn["status"] == "completed":
                            text = final_answer(turn["output"])
                            if incoming.reply_file and turn["result_run_id"]:
                                deliverables = await DeliverableRepository(db).for_web_result(
                                    uid=scope.uid, thread_id=thread_id, turn_id=turn["turn_id"], run_id=turn["result_run_id"]
                                )
                        elif turn["status"] == "waiting":
                            waiting = True
                        elif turn["status"] in {"failed", "cancelled"}:
                            text = "智能体未能完成这条消息。请在智枢查看执行状态。"
                        elif preview_enabled and turn["current_run_id"]:
                            running_turn = turn
                    elif source["status"] in {"cancelled", "rejected", "failed"}:
                        text = "这条消息已停止处理。"
                if text is not None:
                    await reply_if_live(channel, incoming, text)
                    if deliverables:
                        await reply_deliverables(channel, incoming, deliverables)
                    return
                if waiting and not notified_wait:
                    notice = "这条消息需要人工处理，请打开智枢中的对应对话。"
                    try:
                        await send_if_live(channel, incoming.progress or incoming.reply, notice)
                    except Exception:
                        preview_enabled = False
                notified_wait = waiting
                if running_turn:
                    run_id = running_turn["current_run_id"]
                    if run_id != progress_run:
                        progress_run, progress_cursor, progress_text = run_id, "0-0", ""
                    try:
                        new_cursor, new_text = await read_preview(running_turn, progress_cursor, progress_text)
                        if new_text != progress_text and new_text.strip():
                            await send_if_live(channel, incoming.progress, new_text, preview=True)
                        progress_cursor, progress_text = new_cursor, new_text
                    except Exception:
                        # 平台增量显示是可选能力，仍从持久 Turn 发送最终答复。
                        preview_enabled = False
                await asyncio.sleep(2)
    except TimeoutError:
        await reply_if_live(channel, incoming, "智能体仍在处理，请在智枢查看进度。")
    finally:
        if incoming.typing:
            await update_typing(incoming, False)


async def read_preview(turn: dict, cursor: str, text: str) -> tuple[str, str]:
    """只读取当前顶层 Run 的用户可见文本增量。"""
    rows = await list_run_stream_events(turn["current_run_id"], after_seq=cursor, limit=100)
    for row in rows:
        cursor = row["seq"]
        event = row["event"]
        if (
            event["type"] == "agent.session.turn.output_text.delta"
            and event.get("turn_id") == turn["turn_id"]
            and event.get("session_id") == turn["thread_id"]
        ):
            text = (text + event["delta"])[:2400]
    return cursor, text


async def update_typing(incoming: Incoming, active: bool) -> None:
    """以短超时更新平台输入状态，失败时继续回复文本。"""
    try:
        async with asyncio.timeout(4):
            await incoming.typing(active)
    except Exception:
        pass


def final_answer(items: list[dict] | None) -> str:
    """仅提取已绑定到最终 Run 的公开助手消息文本。"""
    sections = []
    for item in items or []:
        if item.get("type") == "message" and item.get("role") == "assistant" and item.get("phase") == "final_answer":
            sections.extend(part["text"] for part in item.get("content", []) if part.get("type") in {"text", "output_text"})
    return "\n\n".join(sections).strip() or "智能体已完成。请在智枢查看结果。"


async def validate_current_owner(db, channel: Channel) -> User:
    """使用仍具备资源访问权限的当前频道身份。"""
    user = await db.scalar(select(User).where(User.uid == channel.uid, User.is_deleted == 0))
    if user is None:
        raise PermissionDeniedError("频道所有者不可用")
    await validate_binding(db, user, channel)
    return user


async def reply_deliverables(channel: Channel, incoming: Incoming, deliverables: list) -> None:
    """只读取当前执行明确发布的成果副本，通过原平台会话发送。"""
    filesystem = Workspace.user_data(channel.uid)
    for item in deliverables:
        if item.size > _MAX_CHANNEL_FILE_BYTES:
            continue
        data = await asyncio.to_thread(filesystem.read_authorized_file, item.saved_path, _MAX_CHANNEL_FILE_BYTES)
        async with pg_manager.get_async_session_context() as db:
            if await live_channel(db, channel.id, channel.revision) is None:
                return
        await incoming.reply_file(IncomingFile(item.name, data, item.mime_type))
