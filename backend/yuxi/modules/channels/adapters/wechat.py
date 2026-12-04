"""微信 iLink 的扫码登录、长轮询与私聊回复。"""

import asyncio
import base64
import hashlib
import mimetypes
import secrets
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from yuxi.modules.channels.adapters._http import FILE_LIMIT, IMAGE_LIMIT, download_media, provider_url, request_json
from yuxi.modules.channels.protocol import Incoming, IncomingFile, Ready, Receive, source_allowed

_API = "https://ilinkai.weixin.qq.com"
_CDN = "https://novac2c.cdn.weixin.qq.com/c2c"
_VERSION = {"channel_version": "1.0.0"}


async def listen(http: aiohttp.ClientSession, config: dict, on_message: Receive, on_ready: Ready) -> None:
    """通过 iLink 已登录账号轮询新消息，并沿原聊天上下文回复。"""
    base_url = _api_origin(config.get("base_url") or _API)
    uin = base64.b64encode(str(secrets.randbits(32)).encode()).decode()
    headers = {
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {config['bot_token']}",
        "X-WECHAT-UIN": uin,
    }

    async def post(action: str, payload: dict, timeout: float = 15) -> dict:
        """向当前微信账号对应的 iLink API 发出授权请求。"""
        value = await request_json(
            http,
            "POST",
            f"{base_url}/ilink/bot/{action}",
            json={**payload, "base_info": _VERSION},
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        )
        if value.get("ret", 0) != 0 or value.get("errcode", 0) != 0:
            raise RuntimeError("微信 iLink 请求失败，请检查扫码登录状态")
        return value

    cursor = ""
    connected = False
    own_id = config.get("account_id")
    while True:
        try:
            updates = await post("getupdates", {"get_updates_buf": cursor}, timeout=45)
        except TimeoutError:
            if connected:
                continue
            raise
        if not connected:
            await on_ready()
            connected = True
        for raw in updates.get("msgs", []):
            sender, message_id, context = raw.get("from_user_id"), raw.get("message_id"), raw.get("context_token")
            if not sender or sender == own_id or not context or message_id is None or raw.get("message_type") != 1:
                continue
            items = raw.get("item_list") or []
            texts = []
            for item in items:
                data = item.get("text_item") or item.get("voice_item") or {}
                if data.get("text"):
                    texts.append(data["text"])
            text = "\n".join(texts).strip()
            images, files = await _attachments(http, items) if source_allowed(config, sender, sender) else ((), ())
            if not text and not images and not files:
                continue

            async def reply(answer: str, to_user: str = sender, context_token: str = context) -> None:
                """把答复绑定到该条微信消息提供的用户和上下文令牌。"""
                for offset in range(0, len(answer), 1500):
                    item = {"type": 1, "text_item": {"text": answer[offset : offset + 1500]}}
                    await post("sendmessage", _message(to_user, context_token, item))

            async def reply_file(file: IncomingFile, to_user: str = sender, context_token: str = context) -> None:
                """加密上传智枢产物，并沿原消息上下文发送文件引用。"""
                data = file.content
                media_type = file.mime_type or ""
                kind = 1 if media_type.startswith("image/") else 2 if media_type.startswith("video/") else 3
                aes_key = secrets.token_bytes(16)
                file_key = secrets.token_hex(16)
                padder = padding.PKCS7(128).padder()
                padded = padder.update(data) + padder.finalize()
                encoder = Cipher(algorithms.AES(aes_key), modes.ECB()).encryptor()
                ciphertext = encoder.update(padded) + encoder.finalize()
                upload = await post(
                    "getuploadurl",
                    {
                        "filekey": file_key,
                        "media_type": kind,
                        "to_user_id": to_user,
                        "rawsize": len(data),
                        "rawfilemd5": hashlib.md5(data, usedforsecurity=False).hexdigest(),
                        "filesize": len(ciphertext),
                        "no_need_thumb": True,
                        "aeskey": aes_key.hex(),
                    },
                )
                cdn_token = await _upload(http, upload, file_key, ciphertext)
                media = {"encrypt_query_param": cdn_token, "aes_key": base64.b64encode(aes_key.hex().encode()).decode(), "encrypt_type": 1}
                if kind == 1:
                    item = {"type": 2, "image_item": {"media": media, "mid_size": len(ciphertext)}}
                elif kind == 2:
                    item = {"type": 5, "video_item": {"media": media, "video_size": len(ciphertext)}}
                else:
                    item = {"type": 4, "file_item": {"media": media, "file_name": file.name, "len": str(len(data))}}
                await post("sendmessage", _message(to_user, context_token, item))

            async def typing(active: bool, to_user: str = sender, context_token: str = context) -> None:
                """使用原微信会话的票据开启或结束输入状态。"""
                try:
                    state = await post("getconfig", {"ilink_user_id": to_user, "context_token": context_token}, timeout=3)
                    if ticket := state.get("typing_ticket"):
                        await post(
                            "sendtyping", {"ilink_user_id": to_user, "typing_ticket": ticket, "status": 1 if active else 2}, timeout=3
                        )
                except (aiohttp.ClientError, RuntimeError, ValueError, TimeoutError):
                    # 输入状态失败不会影响正式回复或文件交付。
                    return

            await on_message(Incoming(str(message_id), sender, sender, text, reply, images, files, reply_file, typing=typing))
        cursor = updates.get("get_updates_buf", cursor)
        if not updates.get("msgs"):
            await asyncio.sleep(0.25)


async def start_registration(http: aiohttp.ClientSession, config: dict) -> tuple[str, dict]:
    """从微信获取交给用户扫码的短期登录地址。"""
    qr = await request_json(http, "GET", f"{_API}/ilink/bot/get_bot_qrcode", params={"bot_type": "3"})
    link = provider_url(qr["qrcode_img_content"], ("weixin.qq.com", "wechat.com", "weixinbridge.com"))
    return link, {"code": qr["qrcode"]}


async def poll_registration(http: aiohttp.ClientSession, state: dict) -> tuple[str, dict]:
    """读取微信扫码进度并仅在确认后移交登录凭据。"""
    result = await request_json(
        http,
        "GET",
        f"{_API}/ilink/bot/get_qrcode_status",
        params={"qrcode": state["code"]},
        headers={"iLink-App-ClientVersion": "1"},
        timeout=aiohttp.ClientTimeout(total=42),
    )
    status = result["status"]
    if status == "confirmed" and result.get("bot_token"):
        return "confirmed", {
            "bot_token": result["bot_token"],
            "base_url": _api_origin(result.get("baseurl") or _API),
            "account_id": result.get("ilink_bot_id") or "",
        }
    if status in {"wait", "scaned", "expired"}:
        return {"wait": "pending", "scaned": "scanned", "expired": "expired"}[status], {}
    raise ValueError("微信返回未知扫码状态")


def _api_origin(url: str) -> str:
    """限制承载微信令牌的 iLink 请求只访问微信官方域名。"""
    origin = urlsplit(provider_url(url, ("weixin.qq.com",)))
    if origin.path not in {"", "/"} or origin.query or origin.fragment:
        raise ValueError("微信返回无效 API 地址")
    return f"{origin.scheme}://{origin.netloc}"


def _message(user: str, context: str, item: dict) -> dict:
    """生成绑定当前会话的微信文本或媒体消息。"""
    return {
        "msg": {
            "from_user_id": "",
            "to_user_id": user,
            "client_id": str(uuid4()),
            "message_type": 2,
            "message_state": 2,
            "context_token": context,
            "item_list": [item],
        }
    }


async def _attachments(http: aiohttp.ClientSession, items: list) -> tuple[tuple[str, ...], tuple[IncomingFile, ...]]:
    """从微信官方 CDN 读取并解密前两项媒体。"""
    images = []
    files = []
    names = {2: "image", 3: "voice", 4: "file", 5: "video"}
    for item in items:
        kind = names.get(item.get("type"))
        if kind is None:
            continue
        attachment = item.get(f"{kind}_item") or {}
        media = attachment.get("media") or {}
        if not media:
            continue
        file_limit = IMAGE_LIMIT if kind == "image" else FILE_LIMIT
        try:
            key = bytes.fromhex(attachment["aeskey"]) if attachment.get("aeskey") else base64.b64decode(media["aes_key"], validate=True)
            if len(key) == 32:
                key = bytes.fromhex(key.decode("ascii"))
            if len(key) != 16:
                continue
            if media.get("full_url"):
                url = provider_url(media["full_url"], ("cdn.weixin.qq.com",))
                query = None
            else:
                url = _CDN + "/download"
                query = {"encrypted_query_param": media["encrypt_query_param"]}
            payload, _ = await download_media(http, url, params=query, limit=file_limit + 16, timeout=aiohttp.ClientTimeout(total=5))
            if not payload:
                continue
            decoder = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            padded = decoder.update(payload) + decoder.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            raw = unpadder.update(padded) + unpadder.finalize()
        except (aiohttp.ClientError, KeyError, TypeError, ValueError, TimeoutError):
            continue
        if 0 < len(raw) <= file_limit:
            if kind == "image":
                images.append(base64.b64encode(raw).decode())
            else:
                default_names = {"file": "微信附件", "video": "微信视频.mp4", "voice": "微信语音.silk"}
                name = attachment.get("file_name") or default_names[kind]
                files.append(IncomingFile(name, raw, mimetypes.guess_type(name)[0]))
        if len(images) + len(files) == 2:
            break
    return tuple(images), tuple(files)


async def _upload(http: aiohttp.ClientSession, response: dict, key: str, data: bytes) -> str:
    """将微信密文发送给 CDN，校验上传成功并读取下载令牌。"""
    if response.get("upload_full_url"):
        url = provider_url(response["upload_full_url"], ("cdn.weixin.qq.com",))
        query = None
    else:
        url = _CDN + "/upload"
        query = {"encrypted_query_param": response["upload_param"], "filekey": key}
    async with http.post(url, params=query, data=data, allow_redirects=False) as uploaded:
        if not 200 <= uploaded.status < 300 or not uploaded.headers.get("x-encrypted-param"):
            raise RuntimeError("微信文件上传失败")
        return uploaded.headers["x-encrypted-param"]
