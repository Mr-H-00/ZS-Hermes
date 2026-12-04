"""飞书和 Lark 的事件长连接、消息 API 与设备授权。"""

import asyncio
import base64
import hashlib
import hmac
import json
import mimetypes
import re
import time
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from google.protobuf.descriptor_pb2 import FieldDescriptorProto, FileDescriptorProto
from google.protobuf.descriptor_pool import DescriptorPool
from google.protobuf.message_factory import GetMessageClass

from yuxi.modules.channels.adapters._http import FILE_LIMIT, IMAGE_LIMIT, download_media, provider_url, request_json
from yuxi.modules.channels.protocol import Incoming, IncomingFile, Ready, Receive, source_allowed

_HOSTS = ("feishu.cn", "larksuite.com")
_REGISTRATION = "/oauth/v1/app/registration"
_REPLY_LENGTH = 4000


def _frame_type():
    """根据飞书公开 SDK 的 pbbp2.proto 字段定义构造长连接帧。"""
    schema = FileDescriptorProto(name="yuxi-feishu-frame.proto", package="pbbp2", syntax="proto2")
    header = schema.message_type.add(name="Header")
    frame = schema.message_type.add(name="Frame")
    required = FieldDescriptorProto.LABEL_REQUIRED
    optional = FieldDescriptorProto.LABEL_OPTIONAL
    for number, name in enumerate(("key", "value"), start=1):
        header.field.add(name=name, number=number, label=required, type=FieldDescriptorProto.TYPE_STRING)
    for number, name in enumerate(("SeqID", "LogID", "service", "method"), start=1):
        kind = FieldDescriptorProto.TYPE_UINT64 if number < 3 else FieldDescriptorProto.TYPE_INT32
        frame.field.add(name=name, number=number, label=required, type=kind)
    frame.field.add(
        name="headers",
        number=5,
        label=FieldDescriptorProto.LABEL_REPEATED,
        type=FieldDescriptorProto.TYPE_MESSAGE,
        type_name=".pbbp2.Header",
    )
    frame.field.add(name="payload", number=8, label=optional, type=FieldDescriptorProto.TYPE_BYTES)
    pool = DescriptorPool()
    pool.Add(schema)
    return GetMessageClass(pool.FindMessageTypeByName("pbbp2.Frame"))


_Frame = _frame_type()


async def listen(http: aiohttp.ClientSession, config: dict, on_message: Receive, on_ready: Ready) -> None:
    """建立飞书应用事件长连接，确认接收并分发消息。"""
    api = _FeishuAPI(http, config)
    endpoint = await api.request(
        "POST",
        "/callback/ws/endpoint",
        headers={"locale": "zh"},
        json={"AppID": config["app_id"], "AppSecret": config["app_secret"]},
    )
    data = endpoint["data"]
    ws_url = provider_url(data["URL"], _HOSTS, "wss")
    service_id = int(parse_qs(urlsplit(ws_url).query)["service_id"][0])
    ping = _Frame(SeqID=0, LogID=0, service=service_id, method=0)
    ping.headers.add(key="type", value="ping")
    interval = float((data.get("ClientConfig") or {}).get("PingInterval", 120))
    bot_id = None
    if config.get("mention_only", True):
        response = await api.request("GET", "/open-apis/bot/v3/info", headers=await api.auth())
        bot_id = response["bot"]["open_id"]
    fragments: dict[str, tuple[float, dict[int, bytes]]] = {}

    async with http.ws_connect(ws_url, heartbeat=30) as socket:
        await on_ready()
        next_ping = 0.0
        while not socket.closed:
            now = time.monotonic()
            if now >= next_ping:
                await socket.send_bytes(ping.SerializeToString())
                next_ping = now + min(300, max(5, interval))
            try:
                wire = await socket.receive(timeout=max(0.01, next_ping - time.monotonic()))
            except TimeoutError:
                continue
            if wire.type == aiohttp.WSMsgType.BINARY:
                frame = _Frame.FromString(wire.data)
                headers = {item.key: item.value for item in frame.headers}
                if frame.method == 0 and headers.get("type") == "pong" and frame.payload:
                    interval = float(json.loads(frame.payload).get("PingInterval", interval))
                if frame.method != 1 or headers.get("type") != "event":
                    continue
                payload = _join_fragments(frame.payload, headers, fragments)
                if payload is None:
                    continue
                try:
                    incoming = await _message(api, config, bot_id, _event_payload(config, payload))
                except (KeyError, TypeError, ValueError):
                    frame.payload = b'{"code":400}'
                    await socket.send_bytes(frame.SerializeToString())
                    continue
                if incoming is not None:
                    await on_message(incoming)
                frame.payload = b'{"code":200}'
                await socket.send_bytes(frame.SerializeToString())
            elif wire.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
    raise ConnectionError("飞书长连接已断开")


async def start_registration(http: aiohttp.ClientSession, config: dict) -> tuple[str, dict]:
    """启动飞书应用设备授权并提取短期扫码地址。"""
    root = _host(config, "accounts")
    await request_json(http, "POST", root + _REGISTRATION, data={"action": "init"})
    data = await request_json(
        http,
        "POST",
        root + _REGISTRATION,
        data={"action": "begin", "archetype": "PersonalAgent", "auth_method": "client_secret", "request_user_info": "open_id"},
    )
    return provider_url(data["verification_uri_complete"], _HOSTS), {
        "code": data["device_code"],
        "domain": config.get("domain", "feishu"),
        "next_poll": time.monotonic() + float(data.get("interval", 5)),
        "interval": float(data.get("interval", 5)),
    }


async def poll_registration(http: aiohttp.ClientSession, state: dict) -> tuple[str, dict]:
    """按飞书指定间隔轮询设备授权，确认后返回应用凭据。"""
    if time.monotonic() < state["next_poll"]:
        return "pending", {}
    root = _host(state, "accounts")
    async with http.post(root + _REGISTRATION, data={"action": "poll", "device_code": state["code"]}, allow_redirects=False) as response:
        if response.status not in {200, 400}:
            raise RuntimeError("飞书扫码授权请求失败")
        result = await response.json(content_type=None)
    if result.get("client_id") and result.get("client_secret"):
        return "confirmed", {"app_id": result["client_id"], "app_secret": result["client_secret"]}
    error = result.get("error")
    if error in {"access_denied", "expired_token"}:
        return "expired", {}
    if error == "slow_down":
        state["interval"] += 5
    elif error != "authorization_pending":
        raise ValueError("飞书返回未知扫码状态")
    state["next_poll"] = time.monotonic() + state["interval"]
    return "pending", {}


class _FeishuAPI:
    """封装单个飞书应用的 HTTP 请求与租户令牌。"""

    def __init__(self, http: aiohttp.ClientSession, config: dict) -> None:
        """保存应用凭据并选定飞书或 Lark 的固定 API 根地址。"""
        self.http = http
        self.base_url = _host(config, "open")
        self.credentials = {"app_id": config["app_id"], "app_secret": config["app_secret"]}
        self.token = ""
        self.expires = 0.0
        self.lock = asyncio.Lock()

    async def auth(self) -> dict[str, str]:
        """刷新临近到期的租户访问令牌并返回认证头。"""
        async with self.lock:
            if time.monotonic() >= self.expires:
                result = await self.request("POST", "/open-apis/auth/v3/tenant_access_token/internal", json=self.credentials)
                self.token = result["tenant_access_token"]
                self.expires = time.monotonic() + max(1, int(result["expire"]) - 60)
            return {"Authorization": f"Bearer {self.token}"}

    async def request(self, method: str, path: str, **kwargs) -> dict:
        """访问该应用域下的固定 API，校验飞书业务状态。"""
        result = await request_json(self.http, method, self.base_url + path, **kwargs)
        if result.get("code", 0) != 0:
            raise RuntimeError("飞书应用请求失败，请检查应用凭据或权限")
        return result


def _host(config: dict, subdomain: str) -> str:
    """在两个预定义提供方之间选择地区域名。"""
    domain = "larksuite.com" if config.get("domain") == "lark" else "feishu.cn"
    return f"https://{subdomain}.{domain}"


def _join_fragments(payload: bytes, headers: dict, fragments: dict) -> bytes | None:
    """按飞书消息 ID 和顺序重组有界分片。"""
    total = int(headers.get("sum", 1))
    if total == 1:
        return payload
    now = time.monotonic()
    for key, (expires, _) in list(fragments.items()):
        if expires < now:
            del fragments[key]
    index = int(headers["seq"])
    key = headers["message_id"]
    if not 1 < total <= 32 or not 0 <= index < total or (key not in fragments and len(fragments) >= 32):
        return None
    _, chunks = fragments.setdefault(key, (now + 10, {}))
    chunks[index] = payload
    if sum(map(len, chunks.values())) > 4 * 1024 * 1024:
        del fragments[key]
        return None
    if len(chunks) != total:
        return None
    del fragments[key]
    return b"".join(chunks[i] for i in range(total))


async def _message(api: _FeishuAPI, config: dict, bot_id: str | None, payload: dict) -> Incoming | None:
    """接收飞书文本、富文本和附件，绑定对原消息的回复。"""
    if payload.get("header", {}).get("event_type") != "im.message.receive_v1":
        return None
    event = payload["event"]
    sender = event.get("sender") or {}
    if sender.get("sender_type") != "user":
        return None
    sender_id = (sender.get("sender_id") or {}).get("open_id")
    message = event.get("message") or {}
    message_id, chat_id = message.get("message_id"), message.get("chat_id")
    if not sender_id or not message_id or not chat_id:
        return None
    group = message.get("chat_type") != "p2p"
    if group and bot_id and not any(item.get("id", {}).get("open_id") == bot_id for item in message.get("mentions") or []):
        return None
    kind = message.get("message_type")
    content = json.loads(message.get("content") or "{}")
    text = ""
    image_keys = []
    file_keys = []
    if kind == "text":
        text = re.sub(r"^\s*(?:@_user_\d+\s*)+", "", content.get("text", "")).strip()
    elif kind == "post":
        text, image_keys = _rich_text(content)
    elif kind == "image" and content.get("image_key"):
        image_keys.append(content["image_key"])
    elif kind in {"file", "audio", "media"} and content.get("file_key"):
        file_keys.append((content["file_key"], content.get("file_name") or "飞书附件"))

    images = []
    files = []
    if source_allowed(config, chat_id, sender_id):
        for key in image_keys[:2]:
            image, _ = await _resource(api, message_id, key, "image", IMAGE_LIMIT)
            if image:
                images.append(base64.b64encode(image).decode())
        for key, name in file_keys:
            raw, declared_name = await _resource(api, message_id, key, "file", FILE_LIMIT)
            if raw:
                filename = declared_name or name
                files.append(IncomingFile(filename, raw, mimetypes.guess_type(filename)[0]))
    if not text and not images and not files:
        return None

    reply_path = f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/reply"
    thread_id = message.get("thread_id")
    conversation_id = f"{chat_id}:thread:{thread_id}" if thread_id else None
    reply_options = {"reply_in_thread": True} if conversation_id else {}
    preview_message_id: str | None = None
    preview_failed = False
    preview_content = ""

    async def update_card(card_id: str, content: str) -> None:
        """更新机器人在原会话发送的飞书消息卡片。"""
        async with asyncio.timeout(4):
            await api.request(
                "PATCH",
                f"/open-apis/im/v1/messages/{quote(card_id, safe='')}",
                headers=await api.auth(),
                json={"content": content},
            )

    async def progress(partial: str) -> None:
        """回复首张进度卡片，收到增量后更新同一张卡片。"""
        nonlocal preview_message_id, preview_failed, preview_content
        if preview_failed:
            return
        content = _answer_card(partial[:_REPLY_LENGTH], "正在生成")
        if content == preview_content:
            return
        try:
            if preview_message_id:
                await update_card(preview_message_id, content)
            else:
                async with asyncio.timeout(4):
                    preview = await api.request(
                        "POST", reply_path, headers=await api.auth(), json={"msg_type": "interactive", "content": content, **reply_options}
                    )
                    preview_message_id = preview["data"]["message_id"]
            preview_content = content
        except (aiohttp.ClientError, KeyError, RuntimeError, ValueError, TimeoutError):
            preview_failed = True

    async def reply(answer: str) -> None:
        """将文本答复发送到飞书原消息所在的聊天或话题。"""
        offset = 0
        if preview_message_id:
            try:
                await update_card(preview_message_id, _answer_card(answer[:_REPLY_LENGTH], "智枢答复"))
                offset = _REPLY_LENGTH
            except (aiohttp.ClientError, KeyError, RuntimeError, ValueError, TimeoutError):
                # 卡片不可编辑时，完整正文仍通过原消息的回复端点交付。
                pass
        for start in range(offset, len(answer), _REPLY_LENGTH):
            await api.request(
                "POST",
                reply_path,
                headers=await api.auth(),
                json={
                    "msg_type": "text",
                    "content": json.dumps({"text": answer[start : start + _REPLY_LENGTH]}, ensure_ascii=False),
                    **reply_options,
                },
            )

    async def reply_file(file: IncomingFile) -> None:
        """上传智枢产物并作为原消息的文件答复发送。"""
        fields = aiohttp.FormData()
        fields.add_field("file_type", "stream")
        fields.add_field("file_name", file.name)
        fields.add_field("file", file.content, filename=file.name, content_type=file.mime_type or "application/octet-stream")
        auth = await api.auth()
        uploaded = await api.request("POST", "/open-apis/im/v1/files", headers=auth, data=fields)
        await api.request(
            "POST",
            reply_path,
            headers=auth,
            json={"msg_type": "file", "content": json.dumps({"file_key": uploaded["data"]["file_key"]}), **reply_options},
        )

    return Incoming(
        message_id, chat_id, sender_id, text, reply, tuple(images), tuple(files), reply_file, conversation_id, progress=progress
    )


def _answer_card(text: str, title: str) -> str:
    """生成可编辑的飞书消息卡片，正文使用纯文本元素。"""
    return json.dumps(
        {
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}},
            "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}],
        },
        ensure_ascii=False,
    )


def _event_payload(config: dict, payload: bytes) -> dict:
    """按平台配置解密事件，校验平台随事件返回的 Verification Token。"""
    data = json.loads(payload)
    encrypted = data.get("encrypt")
    if encrypted:
        if not config.get("encrypt_key"):
            raise ValueError("飞书事件缺少解密密钥")
        ciphertext = base64.b64decode(encrypted, validate=True)
        key = hashlib.sha256(config["encrypt_key"].encode()).digest()
        decoder = Cipher(algorithms.AES(key), modes.CBC(ciphertext[:16])).decryptor()
        padded = decoder.update(ciphertext[16:]) + decoder.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        data = json.loads(unpadder.update(padded) + unpadder.finalize())
    token = data.get("header", {}).get("token")
    configured = config.get("verification_token")
    if configured and token is not None and (not isinstance(token, str) or not hmac.compare_digest(token.encode(), configured.encode())):
        raise ValueError("飞书事件 Verification Token 不匹配")
    return data


def _rich_text(content: dict) -> tuple[str, list[str]]:
    """将飞书富文本按段还原为正文，保留图像资源标识。"""
    if "content" not in content:
        content = content.get("zh_cn") or content.get("en_us") or next(iter(content.values()), {})
    lines = [content.get("title") or ""]
    images = []
    for line in content.get("content") or []:
        pieces = []
        for element in line:
            if element.get("tag") in {"text", "a", "code_block", "md"}:
                pieces.append(element.get("text") or element.get("href") or "")
            elif element.get("tag") == "img" and element.get("image_key"):
                images.append(element["image_key"])
        lines.append("".join(pieces))
    return "\n".join(lines).strip(), images


async def _resource(api: _FeishuAPI, message_id: str, resource_id: str, kind: str, limit: int) -> tuple[bytes, str | None]:
    """通过消息资源接口读取指定尺寸内的飞书图片或文件。"""
    path = f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(resource_id, safe='')}"
    try:
        return await download_media(
            api.http,
            api.base_url + path,
            limit=limit,
            headers=await api.auth(),
            params={"type": kind},
            timeout=aiohttp.ClientTimeout(total=5),
        )
    except (aiohttp.ClientError, KeyError, TimeoutError):
        return b"", None
