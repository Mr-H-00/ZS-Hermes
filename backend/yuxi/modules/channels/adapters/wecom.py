"""企业微信智能机器人长连接、扫码授权与消息回复。"""

import asyncio
import base64
import hashlib
import time
from collections.abc import Iterator
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from yuxi.modules.channels.adapters._http import FILE_LIMIT, IMAGE_LIMIT, download_media, provider_url, request_json
from yuxi.modules.channels.protocol import Incoming, IncomingFile, Ready, Receive, source_allowed
from yuxi.shared.files import detect_media_type, sniff_media_type

_GATEWAY = "wss://openws.work.weixin.qq.com"
_REGISTRATION = "https://work.weixin.qq.com/ai/qc"
_PASSIVE_WINDOW = 170
_CONNECTION_SLOT = object()
_RECONNECT_WAIT = 20


# http 为连接池，config 为频道配置，回调分别接收消息和授权成功通知。
async def listen(http: aiohttp.ClientSession, config: dict, on_message: Receive, on_ready: Ready) -> None:
    """等待企业微信认证回执后开始接收机器人消息。"""
    # Worker 为每个配置版本保留一个字典，连接状态只归该版本使用。
    connection = config.get(_CONNECTION_SLOT)
    if connection is None:
        connection = config[_CONNECTION_SLOT] = _Connection()
    async with http.ws_connect(_GATEWAY, max_msg_size=512 * 1024) as ws:
        socket = _BotSocket(ws)
        req_id = f"aibot_subscribe_{uuid4().hex}"
        await ws.send_json(
            {
                "cmd": "aibot_subscribe",
                "headers": {"req_id": req_id},
                "body": {"bot_id": config["bot_id"], "secret": config["secret"]},
            }
        )
        auth = await ws.receive_json(timeout=10)
        if _request_id(auth) != req_id or auth.get("errcode") != 0:
            raise RuntimeError("企业微信机器人认证失败")
        await on_ready()
        tasks: set[asyncio.Task] = set()
        receive_lock = asyncio.Lock()

        async def receive_in_order(request_id: str, body: dict) -> None:
            """按连接接收顺序提交事件，同时让读循环处理出站回执。"""
            async with receive_lock:
                await _receive(http, config, connection, socket, request_id, body, on_message)

        async with asyncio.TaskGroup() as group:
            heartbeat = group.create_task(socket.heartbeat())
            connection.replace(socket)
            try:
                async for event in ws:
                    if event.type != aiohttp.WSMsgType.TEXT:
                        continue
                    try:
                        frame = event.json()
                    except ValueError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    body = frame.get("body")
                    if frame.get("cmd") == "aibot_msg_callback" and isinstance(body, dict):
                        if len(tasks) >= 16:
                            raise RuntimeError("企业微信消息处理队列已满")
                        task = group.create_task(receive_in_order(_request_id(frame), body))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                    elif frame.get("cmd") == "aibot_event_callback" and isinstance(body, dict):
                        if isinstance(details := body.get("event"), dict) and details.get("eventtype") == "disconnected_event":
                            raise ConnectionError("企业微信机器人连接已被替换")
                    elif waiting := socket.pending.get(_request_id(frame)):
                        if not waiting.done():
                            waiting.set_result(frame)
            finally:
                if connection.current is socket:
                    connection.replace(None)
                heartbeat.cancel()
                for task in tasks:
                    task.cancel()
    raise ConnectionError("企业微信长连接已断开")


# http 为连接池，config 为当前频道配置，返回扫码链接和查询所需的私有请求码。
async def start_registration(http: aiohttp.ClientSession, config: dict) -> tuple[str, dict]:
    """申请企业微信智能机器人的网页扫码授权。"""
    result = await request_json(http, "GET", f"{_REGISTRATION}/generate", params={"source": "yuxi", "plat": "3"})
    data = result.get("data")
    if not isinstance(data, dict) or not data.get("scode"):
        raise RuntimeError("企业微信扫码授权初始化失败")
    qr_url = provider_url(data["auth_url"], ("work.weixin.qq.com",))
    url = urlsplit(qr_url)
    if url.hostname != "work.weixin.qq.com" or url.path != "/ai/qc/c":
        raise ValueError("企业微信扫码授权地址无效")
    return qr_url, {"scode": data["scode"]}


# state 持有扫码请求码，返回当前阶段及确认后应保存的机器人凭据。
async def poll_registration(http: aiohttp.ClientSession, state: dict) -> tuple[str, dict]:
    """查询企业微信扫码确认状态。"""
    result = await request_json(http, "GET", f"{_REGISTRATION}/query_result", params={"scode": state["scode"]})
    data = result.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("企业微信扫码状态无效")
    status = data.get("status")
    if status in {"init", "pending", "scanned", "expired"}:
        return {"init": "pending", "pending": "pending", "scanned": "scanned", "expired": "expired"}[status], {}
    bot = data.get("bot_info")
    if status != "success" or not isinstance(bot, dict) or not bot.get("botid") or not bot.get("secret"):
        raise RuntimeError("企业微信扫码未授予有效的机器人凭据")
    return "confirmed", {"bot_id": bot["botid"], "secret": bot["secret"]}


class _BotSocket:
    """将机器人回复和应用心跳与服务端回执关联。"""

    # ws 为已经建立的企业微信连接。
    def __init__(self, ws: aiohttp.ClientWebSocketResponse):
        """保存连接及各请求等待中的回执。"""
        self.ws = ws
        self.pending: dict[str, asyncio.Future[dict]] = {}

    # req_id 为协议请求 ID，cmd 和 body 指定要发送的平台命令。
    async def send(self, cmd: str, req_id: str, body: dict | None = None) -> dict:
        """发送一帧并在有界时间内等待同一请求的回执。"""
        if req_id in self.pending:
            raise RuntimeError("企业微信机器人请求已在执行")
        ack = asyncio.get_running_loop().create_future()
        self.pending[req_id] = ack
        try:
            frame = {"cmd": cmd, "headers": {"req_id": req_id}}
            if body is not None:
                frame["body"] = body
            await self.ws.send_json(frame)
            response = await asyncio.wait_for(ack, 10)
            if response.get("errcode") != 0:
                raise RuntimeError("企业微信机器人命令未被受理")
            return response
        finally:
            self.pending.pop(req_id, None)

    # 发送端根据平台的心跳回执维持长连接。
    async def heartbeat(self) -> None:
        """定时发送企业微信应用层心跳。"""
        while True:
            await asyncio.sleep(30)
            await self.send("ping", f"ping_{uuid4().hex}")

    # target 为原始会话标识，file 来自经过工作区授权的有界产物。
    async def reply_file(self, target: str, file: IncomingFile) -> None:
        """通过三段式素材上传发送文件到原会话。"""
        if not 5 <= len(file.content) <= FILE_LIMIT:
            raise ValueError("企业微信文件超出大小限制")
        chunk_size = 512 * 1024
        chunks = (len(file.content) + chunk_size - 1) // chunk_size
        initial = await self.send(
            "aibot_upload_media_init",
            f"aibot_upload_media_init_{uuid4().hex}",
            {
                "type": "file",
                "filename": file.name,
                "total_size": len(file.content),
                "total_chunks": chunks,
                "md5": hashlib.md5(file.content, usedforsecurity=False).hexdigest(),
            },
        )
        upload_id = (initial.get("body") or {}).get("upload_id")
        if not upload_id:
            raise RuntimeError("企业微信未返回素材上传标识")
        for index in range(chunks):
            chunk = file.content[index * chunk_size : (index + 1) * chunk_size]
            await self.send(
                "aibot_upload_media_chunk",
                f"aibot_upload_media_chunk_{uuid4().hex}",
                {"upload_id": upload_id, "chunk_index": index, "base64_data": base64.b64encode(chunk).decode()},
            )
        result = await self.send("aibot_upload_media_finish", f"aibot_upload_media_finish_{uuid4().hex}", {"upload_id": upload_id})
        media_id = (result.get("body") or {}).get("media_id")
        if not media_id:
            raise RuntimeError("企业微信未返回已上传的素材标识")
        await self.send(
            "aibot_send_msg", f"aibot_send_msg_{uuid4().hex}", {"chatid": target, "msgtype": "file", "file": {"media_id": media_id}}
        )


class _Connection:
    """跟踪当前配置版本最新通过认证的连接。"""

    # 每个 Worker 频道任务创建一份连接状态，供其重连与待回复调用共享。
    def __init__(self):
        """初始化连接指针和变更通知。"""
        self.current: _BotSocket | None = None
        self.changed = asyncio.Event()

    # socket 为已通过认证的连接，空值表示当前连接已结束。
    def replace(self, socket: _BotSocket | None) -> None:
        """发布新连接状态并唤醒等待重连的回复。"""
        self.current = socket
        self.changed.set()
        self.changed = asyncio.Event()

    # 回复等待应限制时长，允许一次短暂重连完成。
    async def wait(self) -> _BotSocket:
        """等待可用于主动投递的最新连接。"""
        async with asyncio.timeout(_RECONNECT_WAIT):
            while self.current is None or self.current.ws.closed:
                await self.changed.wait()
            return self.current


# body 和 req_id 来自已经认证的连接，回调交付规范化消息及回复目标。
async def _receive(
    http: aiohttp.ClientSession,
    config: dict,
    connection: _Connection,
    socket: _BotSocket,
    req_id: str,
    body: dict,
    on_message: Receive,
) -> None:
    """转换企业微信文本、语音转写和有授权的图片。"""
    if not req_id or body.get("aibotid") != config["bot_id"]:
        return
    sender_data = body.get("from")
    sender_id = sender_data.get("userid") if isinstance(sender_data, dict) else None
    msg_id = body.get("msgid")
    if not all(isinstance(value, str) and value and not any(c.isspace() for c in value) for value in (sender_id, msg_id)):
        return
    chat_type = body.get("chattype")
    if chat_type == "single":
        target = sender_id
        chat_id = f"dm:{target}"
    elif chat_type == "group" and isinstance(target := body.get("chatid"), str) and target:
        chat_id = f"group:{target}"
    else:
        return
    passive_until = time.monotonic() + _PASSIVE_WINDOW

    text_parts = []
    images = []
    files = []
    msg_type = body.get("msgtype")
    parts = [body]
    if msg_type == "mixed" and isinstance(mixed := body.get("mixed"), dict):
        items = mixed.get("msg_item")
        parts = items[:20] if isinstance(items, list) else []
    media_allowed = source_allowed(config, chat_id, sender_id)
    for part in parts:
        if not isinstance(part, dict):
            continue
        kind = part.get("msgtype")
        if kind not in ("text", "voice", "image", "file", "video") or not isinstance(data := part.get(kind), dict):
            continue
        if kind in ("text", "voice") and isinstance(content := data.get("content"), str):
            text_parts.append(content)
        elif kind in ("image", "file", "video") and media_allowed and len(images) + len(files) < 2:
            limit = IMAGE_LIMIT if kind == "image" else FILE_LIMIT
            content, advertised_name = await _media(http, data, limit)
            if content and kind == "image":
                mime = sniff_media_type(content)
                if mime in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
                    images.append(f"data:{mime};base64,{base64.b64encode(content).decode()}")
            elif content:
                name = advertised_name or ("video.mp4" if kind == "video" else "attachment")
                files.append(IncomingFile(name, content, detect_media_type(name, content)))
    text = "\n".join(text_parts).strip()
    if not text and not images and not files:
        return

    stream_id = uuid4().hex
    last_partial = ""

    # 回调的被动回复只能使用最初收到消息的连接。
    def can_reply_passively() -> bool:
        """检查原始回执是否仍可更新。"""
        return connection.current is socket and not socket.ws.closed and time.monotonic() < passive_until

    # content 为当前回复的完整前缀，finish 由 Turn 结束时设置。
    async def send_stream(content: str, *, finish: bool) -> None:
        """用固定的流标识更新原消息。"""
        await socket.send(
            "aibot_respond_msg",
            req_id,
            {"msgtype": "stream", "stream": {"id": stream_id, "content": content, "finish": finish}},
        )

    # partial 为累计答案，读取首段后更新同一条被动回复。
    async def progress(partial: str) -> None:
        """仅在原回调有效时更新可见的生成内容。"""
        nonlocal last_partial
        if not can_reply_passively():
            return
        prefix = next(_text_parts(partial), "")
        if prefix and prefix != last_partial:
            await send_stream(prefix, finish=False)
            last_partial = prefix

    # answer 为当前 Turn 最终结果，超时后主动发送到原会话。
    async def reply(answer: str) -> None:
        """在回调有效期内回复，并将超长结果续发到原会话。"""
        for index, part in enumerate(_text_parts(answer)):
            if index == 0 and can_reply_passively():
                try:
                    await send_stream(part, finish=True)
                    continue
                except (aiohttp.ClientError, ConnectionError, RuntimeError, TimeoutError):
                    pass
            current = await connection.wait()
            await current.send(
                "aibot_send_msg",
                f"aibot_send_msg_{uuid4().hex}",
                {"chatid": target, "msgtype": "markdown", "markdown": {"content": part}},
            )

    # file 是已授权的运行产物，固定使用回调绑定的会话 ID。
    async def reply_file(file: IncomingFile) -> None:
        """把文件发布到企业微信原会话。"""
        current = await connection.wait()
        await current.reply_file(target, file)

    await on_message(Incoming(msg_id, chat_id, sender_id, text, reply, tuple(images), tuple(files), reply_file, progress=progress))


# frame 为企业微信消息或回执，返回可信的字符串请求标识。
def _request_id(frame: object) -> str:
    """隔离畸形帧中的非字符串请求 ID。"""
    headers = frame.get("headers") if isinstance(frame, dict) else None
    req_id = headers.get("req_id") if isinstance(headers, dict) else None
    return req_id if isinstance(req_id, str) else ""


# media 为平台回调中的附件信息，limit 指定解密后允许的最大容量。
async def _media(http: aiohttp.ClientSession, media: dict, limit: int) -> tuple[bytes, str | None]:
    """从官方 CDN 读取附件并按平台约定解密。"""
    try:
        raw_url = media.get("url")
        if not isinstance(raw_url, str):
            return b"", None
        url = provider_url(raw_url, ("work.weixin.qq.com", "wework.qpic.cn", "qycdn.weixin.qq.com"))
        data, name = await download_media(http, url, limit=limit + 32, timeout=aiohttp.ClientTimeout(total=8))
        if data and isinstance(encoded_key := media.get("aeskey"), str) and encoded_key:
            key = base64.b64decode(encoded_key + "=" * (-len(encoded_key) % 4), validate=True)
            if len(key) != 32:
                return b"", None
            decryptor = Cipher(algorithms.AES256(key), modes.CBC(key[:16])).decryptor()
            unpad = padding.PKCS7(256).unpadder()
            data = unpad.update(decryptor.update(data) + decryptor.finalize()) + unpad.finalize()
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return b"", None
    return (data, name) if len(data) <= limit else (b"", None)


# text 为原始回答，逐段返回处在平台 UTF-8 字节限制内的文本。
def _text_parts(text: str) -> Iterator[str]:
    """按 UTF-8 字节切分消息并保留字符边界。"""
    chars: list[str] = []
    size = 0
    for char in text:
        char_size = len(char.encode())
        if size + char_size > 2048:
            yield "".join(chars)
            chars.clear()
            size = 0
        chars.append(char)
        size += char_size
    if chars:
        yield "".join(chars)
