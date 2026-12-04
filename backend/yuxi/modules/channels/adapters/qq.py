"""QQ 官方机器人网关和消息 API。"""

import asyncio
import base64
import re
import time
from urllib.parse import quote

import aiohttp

from yuxi.modules.channels.adapters._http import FILE_LIMIT, IMAGE_LIMIT, download_media, provider_url, request_json
from yuxi.modules.channels.protocol import Incoming, IncomingFile, Ready, Receive, source_allowed

_API = "https://api.sgroup.qq.com"
_INTENTS = (1 << 12) | (1 << 25) | (1 << 30)
_EVENTS = {
    "C2C_MESSAGE_CREATE": ("c2c", "v2/users"),
    "GROUP_AT_MESSAGE_CREATE": ("group", "v2/groups"),
    "GROUP_MESSAGE_CREATE": ("group", "v2/groups"),
    "AT_MESSAGE_CREATE": ("channel", "channels"),
    "DIRECT_MESSAGE_CREATE": ("dm", "dms"),
}


async def listen(http: aiohttp.ClientSession, config: dict, on_message: Receive, on_ready: Ready) -> None:
    """连接 QQ 网关并分发有对应回复地址的消息。"""
    api = _QQAPI(http, config["app_id"], config["client_secret"])
    gateway = await api.request("GET", "gateway")
    ws_url = provider_url(gateway["url"], ("qq.com",), "wss")
    async with http.ws_connect(ws_url, heartbeat=30) as ws:
        hello = await ws.receive_json(timeout=15)
        if hello.get("op") != 10:
            raise ValueError("QQ 网关未返回握手事件")
        interval = float(hello["d"]["heartbeat_interval"]) / 1000
        if not 1 <= interval <= 300:
            raise ValueError("QQ 网关心跳间隔无效")
        token = await api.get_token()
        await ws.send_json({"op": 2, "d": {"token": f"QQBot {token}", "intents": _INTENTS, "shard": [0, 1]}})
        seq, next_heartbeat, waiting_for_heartbeat = None, time.monotonic() + interval, False
        ready = False
        ready_by = time.monotonic() + 15
        while not ws.closed:
            now = time.monotonic()
            if not ready and now >= ready_by:
                raise TimeoutError("QQ 网关握手超时")
            if now >= next_heartbeat:
                if waiting_for_heartbeat:
                    raise TimeoutError("QQ 网关心跳超时")
                await ws.send_json({"op": 1, "d": seq})
                next_heartbeat = now + interval
                waiting_for_heartbeat = True
            next_event = next_heartbeat if ready else min(next_heartbeat, ready_by)
            try:
                frame = await ws.receive(timeout=max(0.01, next_event - time.monotonic()))
            except TimeoutError:
                continue
            if frame.type == aiohttp.WSMsgType.TEXT:
                event = frame.json()
                opcode = event.get("op")
                if opcode == 11:
                    waiting_for_heartbeat = False
                elif opcode == 1:
                    await ws.send_json({"op": 1, "d": seq})
                elif opcode in (7, 9):
                    break
                elif opcode == 0:
                    seq = event.get("s", seq)
                    if event.get("t") == "READY":
                        await on_ready()
                        ready = True
                    elif ready:
                        message = await _parse_message(api, config, event)
                        if message is not None:
                            await on_message(message)
            elif frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
    raise ConnectionError("QQ 网关已断开")


class _QQAPI:
    """持有机器人凭据、短期访问令牌及对应的 QQ 请求。"""

    def __init__(self, http: aiohttp.ClientSession, app_id: str, client_secret: str) -> None:
        """保存 HTTP 会话与该机器人的应用凭据。"""
        self.http = http
        self.app_id = app_id
        self.client_secret = client_secret
        self.token = ""
        self.expires = 0.0
        self.lock = asyncio.Lock()

    async def get_token(self) -> str:
        """串行刷新临近过期的访问令牌。"""
        async with self.lock:
            if time.monotonic() >= self.expires:
                value = await request_json(
                    self.http,
                    "POST",
                    "https://bots.qq.com/app/getAppAccessToken",
                    json={"appId": self.app_id, "clientSecret": self.client_secret},
                )
                self.token = value["access_token"]
                self.expires = time.monotonic() + max(1, int(value["expires_in"]) - 60)
            return self.token

    async def request(self, method: str, path: str, **kwargs) -> dict:
        """向固定 QQ API 根地址发出应用认证请求。"""
        token = await self.get_token()
        headers = {"Authorization": f"QQBot {token}", "X-Union-Appid": self.app_id}
        return await request_json(self.http, method, f"{_API}/{path}", headers=headers, **kwargs)


async def _parse_message(api: _QQAPI, config: dict, event: dict) -> Incoming | None:
    """把 QQ 私聊、群聊和子频道事件转为同一消息格式。"""
    event_type = event.get("t")
    if event_type not in _EVENTS or (event_type == "GROUP_MESSAGE_CREATE" and config.get("mention_only", True)):
        return None
    kind, resource = _EVENTS[event_type]
    raw = event["d"]
    user = raw.get("author") or {}
    if user.get("bot"):
        return None
    user_id = user.get("member_openid") or user.get("user_openid") or user.get("id")
    target = {
        "c2c": user.get("user_openid"),
        "group": raw.get("group_openid"),
        "channel": raw.get("channel_id"),
        "dm": raw.get("guild_id"),
    }[kind]
    message_id = raw.get("id")
    if not all(isinstance(value, str) and value for value in (target, user_id, message_id)):
        return None
    chat_id = f"{kind}:{target}"
    text = re.sub(r"^\s*(?:<@!?\d+>\s*)+", "", raw.get("content", "")).strip()
    passive_until = time.monotonic() + (3600 if kind == "c2c" else 300)
    reply_count = 0

    async def reply(answer: str) -> None:
        """回复当前事件，按 QQ 的每条消息长度和被动回复窗口切分。"""
        nonlocal reply_count
        for start in range(0, len(answer), 1500):
            part = answer[start : start + 1500]
            body: dict = {"content": part}
            if kind in {"c2c", "group"}:
                body["msg_type"] = 0
            if time.monotonic() <= passive_until and reply_count < 5:
                reply_count += 1
                body["msg_id"] = message_id
                if kind in {"c2c", "group"}:
                    body["msg_seq"] = reply_count
            await api.request("POST", f"{resource}/{quote(target, safe='')}/messages", json=body)

    images, files = (), ()
    if source_allowed(config, chat_id, user_id):
        images, files = await _attachments(api.http, raw.get("attachments") or [])
    if not text and not images and not files:
        return None
    return Incoming(message_id, chat_id, user_id, text, reply, images, files)


async def _attachments(http: aiohttp.ClientSession, attachments: list) -> tuple[tuple[str, ...], tuple[IncomingFile, ...]]:
    """从 QQ 官方 CDN 读取前两项附件，将文件和图片交给对应入口。"""
    images = []
    files = []
    for attachment in attachments[:2]:
        mime_type = attachment.get("content_type") or "application/octet-stream"
        is_image = mime_type.startswith("image/")
        url = attachment.get("url") or ""
        if url.startswith("//"):
            url = "https:" + url
        try:
            data, declared_name = await download_media(
                http,
                provider_url(url, ("qq.com", "qq.com.cn", "qpic.cn")),
                limit=IMAGE_LIMIT if is_image else FILE_LIMIT,
                timeout=aiohttp.ClientTimeout(total=5),
            )
        except (aiohttp.ClientError, ValueError, TimeoutError):
            continue
        if data and is_image:
            images.append(base64.b64encode(data).decode())
        elif data:
            files.append(IncomingFile(attachment.get("filename") or declared_name or "QQ附件", data, mime_type))
    return tuple(images), tuple(files)
