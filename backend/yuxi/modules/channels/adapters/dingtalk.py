"""钉钉 Stream 机器人、应用登记与会话回复。"""

import base64
import json
import time
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import aiohttp
from yarl import URL

from yuxi.modules.channels.adapters._http import FILE_LIMIT, IMAGE_LIMIT, download_media, provider_url, request_json
from yuxi.modules.channels.protocol import Incoming, IncomingFile, Ready, Receive, source_allowed
from yuxi.shared.files import detect_media_type, sniff_media_type

_API = "https://api.dingtalk.com"
_REGISTRATION = "https://oapi.dingtalk.com/app/registration"
_MESSAGE_TOPIC = "/v1.0/im/bot/messages/get"


# http 为连接池，config 为机器人凭据及配置，回调通知就绪并接收规范化消息。
async def listen(http: aiohttp.ClientSession, config: dict, on_message: Receive, on_ready: Ready) -> None:
    """申请 Stream 连接票据，确认回调并投递当前机器人的消息。"""
    gateway = await request_json(
        http,
        "POST",
        f"{_API}/v1.0/gateway/connections/open",
        headers={"Accept": "application/json"},
        json={
            "clientId": config["client_id"],
            "clientSecret": config["client_secret"],
            "ua": "Yuxi",
            "subscriptions": [{"type": "CALLBACK", "topic": _MESSAGE_TOPIC}],
        },
    )
    endpoint = URL(provider_url(gateway["endpoint"], ("dingtalk.com",), "wss"))
    if not gateway.get("ticket"):
        raise RuntimeError("钉钉 Stream 网关未返回连接票据")
    api = _RobotAPI(http, config)
    async with http.ws_connect(endpoint.update_query(ticket=gateway["ticket"]), heartbeat=30, max_msg_size=512 * 1024) as socket:
        await on_ready()
        async for event in socket:
            if event.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                frame = event.json()
            except ValueError:
                continue
            if not isinstance(frame, dict) or not isinstance(headers := frame.get("headers"), dict):
                continue
            topic = headers.get("topic")
            if frame.get("type") == "SYSTEM" and topic in {"ping", "disconnect"}:
                await socket.send_json({"code": 200, "headers": headers, "message": "OK", "data": frame.get("data", "")})
                if topic == "disconnect":
                    break
            elif frame.get("type") == "CALLBACK" and topic == _MESSAGE_TOPIC and isinstance(headers.get("messageId"), str):
                message = await _parse_message(api, frame.get("data"))
                if message is not None:
                    await on_message(message)
                await socket.send_json(
                    {
                        "code": 200,
                        "headers": {"contentType": "application/json", "messageId": headers["messageId"]},
                        "message": "OK",
                        "data": '{"response":{"errcode":0,"errmsg":"ok"}}',
                    }
                )
    raise ConnectionError("钉钉 Stream 长连接已断开")


# http 为连接池，config 为当前频道配置，返回授权链接和服务端登记状态。
async def start_registration(http: aiohttp.ClientSession, config: dict) -> tuple[str, dict]:
    """使用钉钉开放平台应用登记流程生成扫码链接。"""
    initial = await request_json(http, "POST", f"{_REGISTRATION}/init", json={"source": "DING_DWS_CLAW"})
    if initial.get("errcode") != 0 or not initial.get("nonce"):
        raise RuntimeError("钉钉应用登记初始化失败")
    result = await request_json(http, "POST", f"{_REGISTRATION}/begin", json={"nonce": initial["nonce"]})
    if result.get("errcode") != 0 or not result.get("device_code"):
        raise RuntimeError("钉钉应用登记启动失败")
    qr_url = provider_url(result["verification_uri_complete"], ("open-dev.dingtalk.com",))
    url = urlsplit(qr_url)
    if url.hostname != "open-dev.dingtalk.com" or url.path != "/openapp/registration/openClaw":
        raise ValueError("钉钉应用登记地址无效")
    return qr_url, {"device_code": result["device_code"]}


# state 持有登记请求的设备码，返回当前状态和确认后应保存的凭据。
async def poll_registration(http: aiohttp.ClientSession, state: dict) -> tuple[str, dict]:
    """轮询钉钉的机器人授权结果。"""
    result = await request_json(http, "POST", f"{_REGISTRATION}/poll", json={"device_code": state["device_code"]})
    if result.get("errcode") != 0:
        raise RuntimeError("钉钉应用登记查询失败")
    status = result.get("status")
    if status in {"WAITING", "CREATING", "EXPIRED"}:
        return {"WAITING": "pending", "CREATING": "scanned", "EXPIRED": "expired"}[status], {}
    if status != "SUCCESS" or not result.get("client_id") or not result.get("client_secret"):
        raise RuntimeError("钉钉应用登记未授予有效凭据")
    return "confirmed", {"client_id": result["client_id"], "client_secret": result["client_secret"], "robot_code": result["client_id"]}


class _RobotAPI:
    """在当前连接内复用钉钉 OAuth access token。"""

    # http 为连接池，config 提供所连接机器人的应用配置。
    def __init__(self, http: aiohttp.ClientSession, config: dict):
        """保存机器人的传输和令牌缓存。"""
        self.http = http
        self.config = config
        self.token = ""
        self.token_expires = 0.0

    # method、path 与 body 确定钉钉请求，返回经过状态检查的对象。
    async def call(self, method: str, path: str, body: dict) -> dict:
        """使用当前机器人的 OAuth 凭据调用官方 API。"""
        token = await self._access_token()
        result = await request_json(self.http, method, f"{_API}{path}", headers={"x-acs-dingtalk-access-token": token}, json=body)
        if result.get("errcode", 0) != 0 or result.get("code", "OK") not in {"OK", 0} or result.get("success") is False:
            raise RuntimeError("钉钉机器人 API 拒绝请求")
        return result

    # 返回当前机器人的 OAuth 凭据，提前更新即将过期的令牌。
    async def _access_token(self) -> str:
        """按有效期复用访问令牌。"""
        if time.monotonic() >= self.token_expires:
            token = await request_json(
                self.http,
                "POST",
                f"{_API}/v1.0/oauth2/accessToken",
                json={"appKey": self.config["client_id"], "appSecret": self.config["client_secret"]},
            )
            self.token = token["accessToken"]
            self.token_expires = time.monotonic() + max(0, float(token["expireIn"]) - 60)
        return self.token

    # chat_id 为规范化会话 ID，message 为原回调，answer 为要发布的最终内容。
    async def reply_text(self, chat_id: str, message: dict, answer: str) -> None:
        """发送原会话的文本回复。"""
        for offset in range(0, len(answer), 1000):
            part = answer[offset : offset + 1000]
            webhook = message.get("sessionWebhook")
            expires = message.get("sessionWebhookExpiredTime")
            if isinstance(webhook, str) and isinstance(expires, (int, float)) and expires > time.time() * 1000:
                url = provider_url(webhook, ("oapi.dingtalk.com",))
                address = urlsplit(url)
                if (
                    address.hostname != "oapi.dingtalk.com"
                    or address.path != "/robot/sendBySession"
                    or not parse_qs(address.query).get("session")
                ):
                    raise ValueError("钉钉会话回复地址无效")
                result = await request_json(self.http, "POST", url, json={"msgtype": "text", "text": {"content": part}})
                if result.get("errcode") != 0:
                    raise RuntimeError("钉钉会话回复失败")
            else:
                await self._send(chat_id, "sampleText", {"content": part})

    # chat_id 为回复会话，file 为已经过工作区授权且有界的产物。
    async def reply_file(self, chat_id: str, file: IncomingFile) -> None:
        """上传钉钉临时素材并将文件发布到对应机器人会话。"""
        if not 0 < len(file.content) <= FILE_LIMIT:
            raise ValueError("钉钉文件超出大小限制")
        form = aiohttp.FormData()
        form.add_field("media", file.content, filename=file.name, content_type=file.mime_type or "application/octet-stream")
        result = await request_json(
            self.http,
            "POST",
            "https://oapi.dingtalk.com/media/upload",
            params={"type": "file", "access_token": await self._access_token()},
            data=form,
        )
        if result.get("errcode") != 0 or not result.get("media_id"):
            raise RuntimeError("钉钉文件上传未被受理")
        extension = PurePosixPath(file.name).suffix.lstrip(".").lower() or "bin"
        await self._send(chat_id, "sampleFile", {"mediaId": result["media_id"], "fileName": file.name, "fileType": extension})

    # code 是平台回调中的下载凭据，limit 限制读取的字节数。
    async def media(self, code: str, limit: int) -> tuple[bytes, str | None]:
        """通过钉钉机器人授权下载图片或文件。"""
        result = await self.call(
            "POST", "/v1.0/robot/messageFiles/download", {"robotCode": self.config["robot_code"], "downloadCode": code}
        )
        url = provider_url(result["downloadUrl"], ("dingtalk.com", "alicdn.com"))
        return await download_media(self.http, url, limit=limit, timeout=aiohttp.ClientTimeout(total=8))

    # key 和 params 指定钉钉消息类型及内容，chat_id 决定群聊或单聊目标。
    async def _send(self, chat_id: str, key: str, params: dict) -> None:
        """发起主动投递并验证钉钉回执。"""
        group = chat_id.startswith("group:")
        target = {"openConversationId": chat_id[6:]} if group else {"userIds": [chat_id[3:]]}
        path = "/v1.0/robot/groupMessages/send" if group else "/v1.0/robot/oToMessages/batchSend"
        result = await self.call(
            "POST", path, {**target, "robotCode": self.config["robot_code"], "msgKey": key, "msgParam": json.dumps(params)}
        )
        if not result.get("processQueryKey") or any(
            result.get(field) for field in ("invalidStaffIdList", "flowControlledStaffIdList", "invalidUserIdList")
        ):
            raise RuntimeError("钉钉机器人回复未被受理")

    # template 为钉钉卡片模板 ID，返回已交付到原会话的卡片跟踪标识。
    async def create_card(self, chat_id: str, template: str, answer: str, *, finished: bool) -> str:
        """在原会话建立一张流式或已完成的机器人卡片。"""
        track_id = uuid4().hex
        params = {"msgContent": answer, "flowStatus": "3" if finished else "2"}
        group = chat_id.startswith("group:")
        space = "IM_GROUP" if group else "IM_ROBOT"
        target = chat_id[6:] if group else chat_id[3:]
        await self.call(
            "POST",
            "/v1.0/card/instances",
            {
                "cardTemplateId": template,
                "outTrackId": track_id,
                "callbackType": "STREAM",
                "cardData": {"cardParamMap": params},
                "imGroupOpenSpaceModel": {"supportForward": False},
                "imRobotOpenSpaceModel": {"supportForward": False},
            },
        )
        robot = self.config["robot_code"]
        model = (
            {"imGroupOpenDeliverModel": {"robotCode": robot}}
            if group
            else {"imRobotOpenDeliverModel": {"robotCode": robot, "spaceType": space}}
        )
        result = await self.call(
            "POST",
            "/v1.0/card/instances/deliver",
            {"outTrackId": track_id, "userIdType": 1, "openSpaceId": f"dtv1.card//{space}.{target}", **model},
        )
        delivered = result.get("result")
        if (
            not isinstance(delivered, list)
            or not delivered
            or any(not isinstance(item, dict) or item.get("success") is not True for item in delivered)
        ):
            raise RuntimeError("钉钉卡片未投递")
        return track_id

    # track_id 为先前投递的卡片，answer 是完整文本，finished 标志流式写入结束。
    async def update_card(self, track_id: str, answer: str, *, finished: bool) -> None:
        """替换原卡片内容，结束时标记完成。"""
        await self.call(
            "PUT",
            "/v1.0/card/streaming",
            {"outTrackId": track_id, "guid": uuid4().hex, "key": "msgContent", "content": answer, "isFull": True, "isFinalize": finished},
        )
        if finished:
            await self.call(
                "PUT",
                "/v1.0/card/instances",
                {
                    "outTrackId": track_id,
                    "cardData": {"cardParamMap": {"msgContent": answer, "flowStatus": "3"}},
                    "cardUpdateOptions": {"updateCardDataByKey": True},
                },
            )


# raw 是 Stream 回调中的 JSON 字符串，返回当前机器人可处理的消息。
async def _parse_message(api: _RobotAPI, raw: object) -> Incoming | None:
    """验证机器人、发送方及会话，转换文本、转写和图片输入。"""
    if not isinstance(raw, str):
        return None
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict) or body.get("robotCode") != api.config["robot_code"]:
        return None
    sender, msg_id = body.get("senderStaffId"), body.get("msgId")
    if not all(isinstance(value, str) and value and not any(c.isspace() for c in value) for value in (sender, msg_id)):
        return None
    kind = body.get("conversationType")
    if kind == "1":
        chat_id = f"dm:{sender}"
    elif kind == "2" and body.get("isInAtList") is True and isinstance(group_id := body.get("conversationId"), str) and group_id:
        chat_id = f"group:{group_id}"
    else:
        return None

    content = body.get("content")
    content = content if isinstance(content, dict) else {}
    message_type = body.get("msgtype")
    text = ""
    attachments = []
    if message_type == "text" and isinstance(text_body := body.get("text"), dict):
        text = text_body.get("content")
    elif message_type == "audio":
        text = content.get("recognition")
    elif message_type in {"picture", "video", "file"}:
        attachments = [(message_type == "picture", content)]
    elif message_type == "richText" and isinstance(items := content.get("richText"), list):
        pieces = [item for item in items[:100] if isinstance(item, dict)]
        text = "".join(item["text"] for item in pieces if isinstance(item.get("text"), str))
        attachments = [(True, item) for item in pieces if item.get("type") == "picture"]
    text = text.strip() if isinstance(text, str) else ""
    images = []
    files = []
    if source_allowed(api.config, chat_id, sender):
        for is_image, item in attachments[:2]:
            code = item.get("downloadCode")
            if not isinstance(code, str) or not code:
                continue
            try:
                data, advertised_name = await api.media(code, IMAGE_LIMIT if is_image else FILE_LIMIT)
            except (aiohttp.ClientError, KeyError, RuntimeError, TimeoutError, ValueError):
                continue
            if data and is_image:
                mime = sniff_media_type(data)
                if mime in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
                    images.append(f"data:{mime};base64,{base64.b64encode(data).decode()}")
            elif data:
                name = item.get("fileName") or advertised_name or ("video.mp4" if message_type == "video" else "attachment")
                if isinstance(name, str):
                    files.append(IncomingFile(name, data, detect_media_type(name, data)))
    if not text and not images and not files:
        return None

    template = api.config.get("card_template_id")
    track_id: str | None = None

    # partial 是净化后的累计输出，仅已配置卡片模板的机器人使用。
    async def progress(partial: str) -> None:
        """创建或继续更新与当前消息关联的卡片。"""
        nonlocal template, track_id
        if not template:
            return
        if track_id is None:
            try:
                track_id = await api.create_card(chat_id, template, partial, finished=False)
            except (aiohttp.ClientError, KeyError, RuntimeError, TimeoutError, ValueError):
                template = None
                raise
        else:
            await api.update_card(track_id, partial, finished=False)

    # answer 为对应 Turn 的最终输出，回复目标来自本次已认证回调。
    async def reply(answer: str) -> None:
        """把结果发布到钉钉原会话。"""
        if template:
            try:
                if track_id is None:
                    await api.create_card(chat_id, template, answer, finished=True)
                else:
                    await api.update_card(track_id, answer, finished=True)
                return
            except (aiohttp.ClientError, KeyError, RuntimeError, TimeoutError, ValueError):
                # 卡片配置或权限失效时，仍将最终结果送回原会话。
                pass
        await api.reply_text(chat_id, body, answer)

    # file 为已授权产物，沿用原会话而不接受额外的接收方参数。
    async def reply_file(file: IncomingFile) -> None:
        """把文件发布到钉钉原会话。"""
        await api.reply_file(chat_id, file)

    return Incoming(msg_id, chat_id, sender, text, reply, tuple(images), tuple(files), reply_file, progress=progress if template else None)
