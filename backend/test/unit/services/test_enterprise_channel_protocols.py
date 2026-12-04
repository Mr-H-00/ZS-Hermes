"""通过本地协议对端验证钉钉与企业微信的真实收发格式。"""

import asyncio
import base64
import hashlib
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from yuxi.modules.channels.adapters import dingtalk, wecom
from yuxi.modules.channels.protocol import Incoming, IncomingFile


class LocalProvider:
    """测试期将供应商 URL 定向到独立 HTTP/WS 对端。"""

    # session 为真实 aiohttp 客户端，server 为协议对端。
    def __init__(self, session: aiohttp.ClientSession, server: TestServer):
        """保留真实传输并替换域名映射。"""
        self.session = session
        self.server = server

    # url 是适配器选择的外部地址，查询参数作为协议数据保留。
    def request(self, method: str, url: str, **kwargs):
        """向对端发送客户端构造的 HTTP 请求。"""
        target = self.server.make_url(URL(url).relative())
        return self.session.request(method, target, **kwargs)

    # url 是平台授权的附件下载地址。
    def get(self, url: str, **kwargs):
        """将附件 URL 映射到本地对端。"""
        return self.request("GET", url, **kwargs)

    # url 是适配器选择的网关，企微固定域名无路径时使用根路由。
    def ws_connect(self, url: str, **kwargs):
        """使用本地 WebSocket 对端模拟网关。"""
        uri = URL(url)
        return self.session.ws_connect(self.server.make_url(uri.relative()), **kwargs)


# 测试覆盖钉钉回调的机器人校验、ACK 以及原群的主动回复。
@pytest.mark.asyncio
@pytest.mark.parametrize("card_mode", ["disabled", "available", "rejected"])
async def test_dingtalk_acknowledges_callbacks_and_replies_to_origin_group(card_mode: str) -> None:
    """仅允许匹配机器人的群 @ 消息进入频道用例。"""
    app = web.Application()
    submissions = []
    callback_acks = []
    gateway_requests = []
    uploads = []
    card_requests = []

    # 请求由适配器使用测试凭据发起，返回测试流网关地址和票据。
    async def gateway(request: web.Request) -> web.Response:
        """记录真实网关请求的订阅和凭据协议。"""
        gateway_requests.append(await request.json())
        return web.json_response({"endpoint": "wss://wss-open-connection.dingtalk.com/connect", "ticket": "fixture-ticket"})

    # 请求对应 Stream 握手，发送应忽略及应接受的两个群回调。
    async def websocket(request: web.Request) -> web.WebSocketResponse:
        """验证回调确认保持每条消息的协议头标识。"""
        assert request.query["ticket"] == "fixture-ticket"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        body = {
            "msgId": "platform-msg",
            "senderStaffId": "origin-user",
            "conversationType": "2",
            "conversationId": "origin-group",
            "isInAtList": True,
            "msgtype": "text",
            "text": {"content": "  频道测试  "},
        }
        for index, robot in enumerate(("foreign-bot", "fixture-robot", "fixture-robot")):
            details = (
                body
                if index < 2
                else {**body, "msgId": "file-message", "msgtype": "file", "content": {"downloadCode": "file-code", "fileName": "input.txt"}}
            )
            await ws.send_json(
                {
                    "type": "CALLBACK",
                    "headers": {"topic": "/v1.0/im/bot/messages/get", "messageId": str(index)},
                    "data": json.dumps({**details, "robotCode": robot}),
                }
            )
            callback_acks.append(await ws.receive_json())
        await ws.close()
        return ws

    # 请求携带这台机器人的应用凭据，返回短期访问令牌。
    async def token(request: web.Request) -> web.Response:
        """验证主动回复使用对应应用的 OAuth 令牌。"""
        assert await request.json() == {"appKey": "fixture-client", "appSecret": "fixture-secret"}
        return web.json_response({"accessToken": "fixture-token", "expireIn": 7200})

    # 请求对应群机器人主动发送接口，回读真实投递的 JSON。
    async def send(request: web.Request) -> web.Response:
        """记录外部回复的目标和文本。"""
        assert request.headers["x-acs-dingtalk-access-token"] == "fixture-token"
        submissions.append(await request.json())
        return web.json_response({"processQueryKey": "fixture-out"})

    # 对端记录创建、投递和更新，拒绝的模板可验证文本回退。
    async def card(request: web.Request) -> web.Response:
        """回读卡片 API 的目标、内容和终结标志。"""
        card_requests.append((request.method, request.path, await request.json()))
        if card_mode == "rejected":
            return web.json_response({"code": "InvalidTemplate"}, status=400)
        return web.json_response({"result": [{"success": True}]} if request.path.endswith("/deliver") else {})

    # 发起已授权的附件下载后，API 返回经过客户端约束校验的 CDN 地址。
    async def download_ticket(request: web.Request) -> web.Response:
        """确认下载使用钉钉回调提供的素材凭据。"""
        assert await request.json() == {"robotCode": "fixture-robot", "downloadCode": "file-code"}
        return web.json_response({"downloadUrl": "https://media.dingtalk.com/download"})

    # 合法的下载地址返回小型文本附件。
    async def download(request: web.Request) -> web.Response:
        """让接收方读取真实附件字节。"""
        return web.Response(body=b"fixture input", headers={"Content-Disposition": 'attachment; filename="download.txt"'})

    # 请求为钉钉文件上传端点，回读 multipart 完整载荷。
    async def upload(request: web.Request) -> web.Response:
        """验证钉钉上传的文件名、字节和 Token。"""
        assert request.query == {"access_token": "fixture-token", "type": "file"}
        reader = await request.multipart()
        part = await reader.next()
        uploads.append((part.name, part.filename, await part.read()))
        return web.json_response({"errcode": 0, "media_id": "fixture-media"})

    # message 是外部消息，回调通过其附带的回复能力完成回复。
    async def receive(message: Incoming) -> None:
        """检查应用读取的发件人、会话及归一化文本。"""
        if message.message_id == "file-message":
            assert message.files == (IncomingFile("input.txt", b"fixture input", "text/plain"),)
            assert message.reply_file is not None
            await message.reply_file(IncomingFile("output.txt", b"fixture output", "text/plain"))
            return
        assert (message.message_id, message.chat_id, message.sender_id, message.text) == (
            "platform-msg",
            "group:origin-group",
            "origin-user",
            "频道测试",
        )
        if card_mode == "available":
            assert message.progress is not None
            await message.progress("生成中")
            await message.progress("生成的内容")
        elif card_mode == "rejected":
            assert message.progress is not None
            with pytest.raises(RuntimeError, match="HTTP 400"):
                await message.progress("生成中")
        else:
            assert message.progress is None
        await message.reply("收到")

    ready = asyncio.Event()

    # 回调确认测试对端的网关已建立。
    async def on_ready() -> None:
        """记录钉钉连接的就绪状态。"""
        ready.set()

    app.router.add_post("/v1.0/gateway/connections/open", gateway)
    app.router.add_get("/connect", websocket)
    app.router.add_post("/v1.0/oauth2/accessToken", token)
    app.router.add_post("/v1.0/robot/groupMessages/send", send)
    app.router.add_post("/v1.0/card/instances", card)
    app.router.add_post("/v1.0/card/instances/deliver", card)
    app.router.add_put("/v1.0/card/streaming", card)
    app.router.add_put("/v1.0/card/instances", card)
    app.router.add_post("/v1.0/robot/messageFiles/download", download_ticket)
    app.router.add_get("/download", download)
    app.router.add_post("/media/upload", upload)
    async with TestServer(app) as server, aiohttp.ClientSession() as client:
        with pytest.raises(ConnectionError, match="长连接已断开"):
            await asyncio.wait_for(
                dingtalk.listen(
                    LocalProvider(client, server),
                    {
                        "client_id": "fixture-client",
                        "client_secret": "fixture-secret",
                        "robot_code": "fixture-robot",
                        "allowed_chat_ids": ["group:origin-group"],
                        **({"card_template_id": "fixture-template"} if card_mode != "disabled" else {}),
                    },
                    receive,
                    on_ready,
                ),
                5,
            )
    assert ready.is_set()
    assert gateway_requests[0]["subscriptions"] == [{"type": "CALLBACK", "topic": "/v1.0/im/bot/messages/get"}]
    assert [ack["headers"]["messageId"] for ack in callback_acks] == ["0", "1", "2"]
    assert all(json.loads(ack["data"])["response"]["errcode"] == 0 for ack in callback_acks)
    sent_messages = [(item["openConversationId"], item["msgKey"], json.loads(item["msgParam"])) for item in submissions]
    assert sent_messages[-1] == ("origin-group", "sampleFile", {"fileName": "output.txt", "fileType": "txt", "mediaId": "fixture-media"})
    if card_mode == "available":
        assert len(sent_messages) == 1
        assert [(method, path) for method, path, _ in card_requests] == [
            ("POST", "/v1.0/card/instances"),
            ("POST", "/v1.0/card/instances/deliver"),
            ("PUT", "/v1.0/card/streaming"),
            ("PUT", "/v1.0/card/streaming"),
            ("PUT", "/v1.0/card/instances"),
        ]
        assert len({body["outTrackId"] for _, _, body in card_requests}) == 1
        assert card_requests[0][2]["cardData"]["cardParamMap"] == {"msgContent": "生成中", "flowStatus": "2"}
        assert card_requests[1][2]["openSpaceId"] == "dtv1.card//IM_GROUP.origin-group"
        assert [(item["content"], item["isFinalize"]) for _, _, item in card_requests[2:4]] == [("生成的内容", False), ("收到", True)]
        assert card_requests[-1][2]["cardData"]["cardParamMap"] == {"msgContent": "收到", "flowStatus": "3"}
    else:
        assert sent_messages[:-1] == [("origin-group", "sampleText", {"content": "收到"})]
        assert len(card_requests) == (1 if card_mode == "rejected" else 0)
    assert uploads == [("media", "output.txt", b"fixture output")]


# authorized 控制模拟平台认证结果，拒绝时必须零就绪和零消息。
@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [True, False])
async def test_wecom_authenticates_before_receiving_and_sends_matching_request_reply(authorized: bool) -> None:
    """通过真实帧验证企微回复复用来信请求 ID。"""
    app = web.Application()
    ready = asyncio.Event()
    received = []
    replies = []
    media_frames = []

    # 请求对应企微长连接，按平台协议返回认证、消息及回复回执。
    async def websocket(request: web.Request) -> web.WebSocketResponse:
        """模拟独立供应商实现并回读真实订阅与回复帧。"""
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        auth = await ws.receive_json()
        assert auth["cmd"] == "aibot_subscribe"
        assert auth["body"] == {"bot_id": "fixture-bot", "secret": "fixture-secret"}
        await ws.send_json({"headers": auth["headers"], "errcode": 0 if authorized else 40001})
        if authorized:
            await ws.send_json(
                {
                    "cmd": "aibot_msg_callback",
                    "headers": {"req_id": "fixture-request"},
                    "body": {
                        "aibotid": "fixture-bot",
                        "msgid": "fixture-message-id",
                        "from": {"userid": "fixture-user"},
                        "chattype": "single",
                        "msgtype": "text",
                        "text": {"content": "频道连接"},
                    },
                }
            )
            for _ in range(3):
                reply = await ws.receive_json()
                replies.append(reply)
                await ws.send_json({"headers": reply["headers"], "errcode": 0})
            for response_body in ({"upload_id": "fixture-upload"}, {}, {"media_id": "fixture-media"}, {}):
                frame = await ws.receive_json()
                media_frames.append((frame["cmd"], frame["body"]))
                await ws.send_json({"headers": frame["headers"], "errcode": 0, "body": response_body})
            await ws.close()
        return ws

    # message 的回复会等待关联请求被平台确认。
    async def receive(message: Incoming) -> None:
        """记录发送方和输入并调用原会话回复。"""
        received.append((message.message_id, message.chat_id, message.sender_id, message.text))
        assert message.progress is not None
        await message.progress("生成")
        await message.progress("生成中")
        await message.reply("确认")
        assert message.reply_file is not None
        await message.reply_file(IncomingFile("output.txt", b"fixture output", "text/plain"))

    # 此回调标识认证已经过供应商确认。
    async def on_ready() -> None:
        """记录企业微信认证成功。"""
        ready.set()

    app.router.add_get("/", websocket)
    error, match = (ConnectionError, "长连接已断开") if authorized else (RuntimeError, "认证失败")
    async with TestServer(app) as server, aiohttp.ClientSession() as client:
        with pytest.raises(error, match=match):
            await asyncio.wait_for(
                wecom.listen(LocalProvider(client, server), {"bot_id": "fixture-bot", "secret": "fixture-secret"}, receive, on_ready), 5
            )
    assert ready.is_set() is authorized
    if authorized:
        assert received == [("fixture-message-id", "dm:fixture-user", "fixture-user", "频道连接")]
        assert len(replies) == 3
        assert all(reply["cmd"] == "aibot_respond_msg" and reply["headers"] == {"req_id": "fixture-request"} for reply in replies)
        streams = [reply["body"]["stream"] for reply in replies]
        assert len({stream["id"] for stream in streams}) == 1
        assert [(stream["content"], stream["finish"]) for stream in streams] == [("生成", False), ("生成中", False), ("确认", True)]
        assert media_frames == [
            (
                "aibot_upload_media_init",
                {
                    "type": "file",
                    "filename": "output.txt",
                    "total_size": 14,
                    "total_chunks": 1,
                    "md5": hashlib.md5(b"fixture output", usedforsecurity=False).hexdigest(),
                },
            ),
            (
                "aibot_upload_media_chunk",
                {"upload_id": "fixture-upload", "chunk_index": 0, "base64_data": base64.b64encode(b"fixture output").decode()},
            ),
            ("aibot_upload_media_finish", {"upload_id": "fixture-upload"}),
            ("aibot_send_msg", {"chatid": "fixture-user", "msgtype": "file", "file": {"media_id": "fixture-media"}}),
        ]
    else:
        assert received == replies == []


# 模拟机器人处理消息期间断开，在同一配置版本的新连接上读取最终回复。
@pytest.mark.asyncio
async def test_wecom_replies_to_the_original_chat_after_reconnecting() -> None:
    """回调关联的旧连接退出后，回复通过新认证连接主动发送。"""
    app = web.Application()
    pending = asyncio.get_running_loop().create_future()
    attempts = 0
    deliveries = []

    # 对端在第一次连接上交付回调并断开，在第二次连接上接收主动回复。
    async def websocket(request: web.Request) -> web.WebSocketResponse:
        """提供两次独立的企微认证并记录回复目的地。"""
        nonlocal attempts
        attempts += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        auth = await ws.receive_json()
        await ws.send_json({"headers": auth["headers"], "errcode": 0})
        if attempts == 1:
            await ws.send_json(
                {
                    "cmd": "aibot_msg_callback",
                    "headers": {"req_id": "original-request"},
                    "body": {
                        "aibotid": "fixture-bot",
                        "msgid": "fixture-message",
                        "from": {"userid": "fixture-user"},
                        "chattype": "group",
                        "chatid": "original-group",
                        "msgtype": "text",
                        "text": {"content": "原会话"},
                    },
                }
            )
            await pending
        else:
            delivery = await ws.receive_json()
            deliveries.append(delivery)
            await ws.send_json({"headers": delivery["headers"], "errcode": 0})
        await ws.close()
        return ws

    # message 由第一条连接收到，并在重接完成时使用同一个回复回调。
    async def receive(message: Incoming) -> None:
        """保存入站消息及其回复目标。"""
        pending.set_result(message)

    # 认证结果由真实连接流程核实，这里无需额外观察。
    async def on_ready() -> None:
        """接受就绪通知。"""

    app.router.add_get("/", websocket)
    config = {"bot_id": "fixture-bot", "secret": "fixture-secret"}
    async with TestServer(app) as server, aiohttp.ClientSession() as client:
        http = LocalProvider(client, server)
        with pytest.raises(ConnectionError, match="长连接已断开"):
            await asyncio.wait_for(wecom.listen(http, config, receive, on_ready), timeout=3)
        message = pending.result()
        assert message.chat_id == "group:original-group"
        reply = asyncio.create_task(message.reply("重连后的回答"))
        try:
            await asyncio.sleep(0)
            assert not reply.done()
            with pytest.raises(ConnectionError, match="长连接已断开"):
                await asyncio.wait_for(wecom.listen(http, config, receive, on_ready), timeout=3)
            await asyncio.wait_for(reply, timeout=3)
        finally:
            reply.cancel()
            await asyncio.gather(reply, return_exceptions=True)
    assert attempts == 2
    assert [(frame["cmd"], frame["body"]) for frame in deliveries] == [
        ("aibot_send_msg", {"chatid": "original-group", "msgtype": "markdown", "markdown": {"content": "重连后的回答"}})
    ]


# platform 确定测试的登记协议，host 校验拒绝伪装成平台的二维码入口。
@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["dingtalk", "wecom"])
async def test_enterprise_registration_maps_platform_credentials_and_rejects_foreign_qr(platform: str) -> None:
    """扫码登记从对端读取产品需要的机器人标识和凭据。"""
    app = web.Application()
    valid_url = (
        "https://open-dev.dingtalk.com/openapp/registration/openClaw?code=example"
        if platform == "dingtalk"
        else "https://work.weixin.qq.com/ai/qc/c?code=example"
    )
    next_url = valid_url

    # 请求对应登记初始化、二维码或后续查询，返回协议规定的独立响应。
    async def register(request: web.Request) -> web.Response:
        """使用真实 JSON 协议映射各供应商的登记字段。"""
        if request.path.endswith("/init"):
            assert await request.json() == {"source": "DING_DWS_CLAW"}
            return web.json_response({"errcode": 0, "nonce": "fixture-nonce"})
        if request.path.endswith("/begin"):
            assert await request.json() == {"nonce": "fixture-nonce"}
            return web.json_response({"errcode": 0, "device_code": "fixture-device", "verification_uri_complete": next_url})
        if request.path.endswith("/poll"):
            assert await request.json() == {"device_code": "fixture-device"}
            return web.json_response({"errcode": 0, "status": "SUCCESS", "client_id": "fixture-robot", "client_secret": "fixture-secret"})
        if request.path.endswith("/generate"):
            return web.json_response({"data": {"scode": "fixture-scan", "auth_url": next_url}})
        assert request.query["scode"] == "fixture-scan"
        return web.json_response({"data": {"status": "success", "bot_info": {"botid": "fixture-robot", "secret": "fixture-secret"}}})

    if platform == "dingtalk":
        app.router.add_post("/app/registration/{operation}", register)
        module = dingtalk
        expected = {"client_id": "fixture-robot", "client_secret": "fixture-secret", "robot_code": "fixture-robot"}
    else:
        app.router.add_get("/ai/qc/{operation}", register)
        module = wecom
        expected = {"bot_id": "fixture-robot", "secret": "fixture-secret"}
    async with TestServer(app) as server, aiohttp.ClientSession() as client:
        http = LocalProvider(client, server)
        url, state = await module.start_registration(http, {})
        assert url == valid_url
        assert await module.poll_registration(http, state) == ("confirmed", expected)

        next_url = valid_url.replace(".com/", ".com.example.invalid/")
        with pytest.raises(ValueError, match="无效地址"):
            await module.start_registration(http, {})
