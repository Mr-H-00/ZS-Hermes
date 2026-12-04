"""外部平台适配器和频道运行的消息契约。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IncomingFile:
    """平台文件及内容类型，交由工作区与平台各自的边界处理。"""

    name: str
    content: bytes
    mime_type: str | None = None


@dataclass(frozen=True, slots=True)
class Incoming:
    """平台已认证连接上的单条事件及原会话的回复函数。"""

    message_id: str
    chat_id: str
    sender_id: str
    text: str
    reply: Callable[[str], Awaitable[None]]
    images: tuple[str, ...] = ()
    files: tuple[IncomingFile, ...] = ()
    reply_file: Callable[[IncomingFile], Awaitable[None]] | None = None
    conversation_id: str | None = None
    progress: Callable[[str], Awaitable[None]] | None = None
    typing: Callable[[bool], Awaitable[None]] | None = None


Receive = Callable[[Incoming], Awaitable[None]]
Ready = Callable[[], Awaitable[None]]


def source_allowed(settings: dict, chat_id: str, sender_id: str) -> bool:
    """消息来源必须满足所有已填写的白名单，空名单仅允许调用方处理身份查询。"""
    chats = settings.get("allowed_chat_ids") or []
    users = settings.get("allowed_user_ids") or []
    return bool(chats or users) and (not chats or chat_id in chats) and (not users or sender_id in users)
