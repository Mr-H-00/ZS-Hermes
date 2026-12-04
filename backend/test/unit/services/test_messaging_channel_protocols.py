"""使用独立的平台样本验证频道转换、回复与失败边界。"""

import hashlib
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from yuxi.modules.channels.adapters import feishu, qq, wechat
from yuxi.modules.channels.adapters._http import provider_url
from yuxi.modules.channels.dispatch import redact_reply
from yuxi.modules.channels.protocol import IncomingFile


@pytest.mark.parametrize(
    "url",
    ["http://feishu.cn/path", "https://feishu.cn.evil.test", "https://x@feishu.cn/", "https://feishu.cn:4433/"],
)
def test_provider_url_rejects_cross_origin(url):
    """防止媒体和认证 URL 脱离平台的 HTTPS 端点。"""
    with pytest.raises(ValueError, match="无效地址"):
        provider_url(url, ("feishu.cn",))


def test_feishu_binary_frame_matches_sdk_wire_fields():
    """用平台 ping 样本核对各 Protobuf 字段的序号与编码。"""
    wire = bytes.fromhex("08001000180320002a0c0a0474797065120470696e67")
    frame = feishu._Frame.FromString(wire)
    assert frame.service == 3 and frame.method == 0
    assert [(header.key, header.value) for header in frame.headers] == [("type", "ping")]
    assert frame.SerializeToString() == wire


def test_channel_preview_withholds_token_prefix_between_updates():
    """增量断点不能向外部会话提前发送已知凭据或令牌。"""
    secret = "test-platform-credential-secret"
    assert redact_reply(f"结果：{secret[:16]}", [secret], preview=True) == "结果："
    assert redact_reply(f"结果：{secret}", [secret], preview=True) == "结果：[已隐藏]"
    assert redact_reply("结果：sk-short-fragment", [], preview=True) == "结果："
    assert redact_reply("结果：-----BEGIN PRIVATE KEY-----\nABC", [], preview=True) == "结果："
    assert redact_reply("结果：普通文字", [], preview=True) == "结果：普通文字"


@pytest.mark.asyncio
async def test_feishu_file_ingress_and_reply_are_bound_to_received_topic(monkeypatch):
    """核对文件资源与原消息关联，文本及文件均回到原话题。"""
    api = feishu._FeishuAPI(object(), {"app_id": "bot", "app_secret": "secret"})
    api.auth = AsyncMock(return_value={"Authorization": "Bearer platform-token"})
    api.request = AsyncMock(side_effect=[{"data": {"file_key": "file_uploaded"}}, {}, {}, {}])
    download = AsyncMock(return_value=(b"quarterly report", "quarter.pdf"))
    monkeypatch.setattr(feishu, "download_media", download)
    payload = {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_person"}},
            "message": {
                "message_id": "om_42",
                "chat_id": "oc_team",
                "thread_id": "omt_alpha",
                "chat_type": "group",
                "message_type": "file",
                "content": '{"file_key":"file_original","file_name":"name.pdf"}',
                "mentions": [{"id": {"open_id": "ou_bot"}}],
            },
        },
    }
    assert await feishu._message(api, {"allowed_chat_ids": ["oc_team"]}, "ou_someone_else", payload) is None
    assert await feishu._message(api, {"allowed_chat_ids": ["oc_other"]}, "ou_bot", payload) is None
    download.assert_not_called()

    incoming = await feishu._message(api, {"allowed_chat_ids": ["oc_team"]}, "ou_bot", payload)
    assert incoming.chat_id == "oc_team"
    assert incoming.files == (IncomingFile("quarter.pdf", b"quarterly report", "application/pdf"),)
    assert download.await_args.args[1] == "https://open.feishu.cn/open-apis/im/v1/messages/om_42/resources/file_original"
    await incoming.reply_file(IncomingFile("summary.txt", b"summary", "text/plain"))
    assert api.request.await_args_list[0].args == ("POST", "/open-apis/im/v1/files")
    assert api.request.await_args.args == ("POST", "/open-apis/im/v1/messages/om_42/reply")
    assert api.request.await_args.kwargs["json"] == {
        "msg_type": "file",
        "content": '{"file_key": "file_uploaded"}',
        "reply_in_thread": True,
    }
    await incoming.reply("在原话题回复")
    assert api.request.await_args.kwargs["json"]["reply_in_thread"] is True

    event_message = payload["event"]["message"]
    event_message["thread_id"] = "omt_beta"
    other_topic = await feishu._message(api, {"allowed_chat_ids": ["oc_team"]}, "ou_bot", payload)
    assert other_topic.chat_id == incoming.chat_id
    assert incoming.conversation_id and other_topic.conversation_id
    assert incoming.conversation_id != other_topic.conversation_id

    event_message.pop("thread_id")
    event_message["root_id"] = "om_quote"
    ordinary_chat = await feishu._message(api, {"allowed_chat_ids": ["oc_team"]}, "ou_bot", payload)
    assert ordinary_chat.conversation_id is None
    await ordinary_chat.reply("在群里引用原消息")
    assert "reply_in_thread" not in api.request.await_args.kwargs["json"]


@pytest.mark.parametrize("allow_card_edit", [True, False])
@pytest.mark.asyncio
async def test_feishu_progress_card_finishes_or_replies_with_full_text(allow_card_edit):
    """飞书应编辑原话题的进度卡片，编辑失败时仍给出完整文本。"""
    api = feishu._FeishuAPI(object(), {"app_id": "bot", "app_secret": "secret"})
    api.auth = AsyncMock(return_value={"Authorization": "Bearer platform-token"})
    update_result = {} if allow_card_edit else RuntimeError("card permission denied")
    api.request = AsyncMock(side_effect=[{"data": {"message_id": "om_preview"}}, update_result, update_result, {}])
    payload = {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_person"}},
            "message": {
                "message_id": "om_42",
                "chat_id": "oc_team",
                "thread_id": "omt_alpha",
                "chat_type": "group",
                "message_type": "text",
                "content": '{"text":"收到"}',
            },
        },
    }
    incoming = await feishu._message(api, {"allowed_chat_ids": ["oc_team"]}, None, payload)
    await incoming.progress("进度")
    await incoming.progress("后续进度")
    await incoming.reply("完整答复")
    calls = api.request.await_args_list
    assert calls[0].args == ("POST", "/open-apis/im/v1/messages/om_42/reply")
    assert calls[0].kwargs["json"]["msg_type"] == "interactive"
    assert calls[0].kwargs["json"]["reply_in_thread"] is True
    assert calls[1].args == calls[2].args == ("PATCH", "/open-apis/im/v1/messages/om_preview")
    if allow_card_edit:
        assert len(calls) == 3
        card = json.loads(calls[2].kwargs["json"]["content"])
        assert card["elements"][0]["text"] == {"tag": "plain_text", "content": "完整答复"}
    else:
        assert calls[3].args == calls[0].args
        assert calls[3].kwargs["json"]["msg_type"] == "text"
        assert json.loads(calls[3].kwargs["json"]["content"]) == {"text": "完整答复"}


@pytest.mark.asyncio
async def test_qq_group_mention_and_passive_reply_sequence():
    """仅处理群组提及事件，并使用同一原消息 ID 为分片逐一编号。"""
    api = qq._QQAPI(object(), "bot", "secret")
    api.request = AsyncMock(return_value={})
    event = {
        "t": "GROUP_AT_MESSAGE_CREATE",
        "d": {"id": "message_42", "group_openid": "groupA", "author": {"member_openid": "userA"}, "content": "<@!12> 你好"},
    }
    assert await qq._parse_message(api, {"mention_only": True}, {**event, "t": "GROUP_MESSAGE_CREATE"}) is None
    message = await qq._parse_message(api, {"mention_only": True}, event)
    assert (message.chat_id, message.sender_id, message.text) == ("group:groupA", "userA", "你好")
    await message.reply("中" * 1900)
    calls = api.request.await_args_list
    assert [call.args for call in calls] == [("POST", "v2/groups/groupA/messages")] * 2
    assert [call.kwargs["json"]["msg_seq"] for call in calls] == [1, 2]
    assert {call.kwargs["json"]["msg_id"] for call in calls} == {"message_42"}
    assert "".join(call.kwargs["json"]["content"] for call in calls) == "中" * 1900


@pytest.mark.asyncio
async def test_wechat_typing_and_file_reply_retain_original_context(monkeypatch):
    """让微信消费两条消息，确认输入状态及文件回复使用第一条的上下文。"""
    data = {
        "msgs": [
            {
                "message_id": n,
                "from_user_id": "friend",
                "message_type": 1,
                "context_token": f"context-{n}",
                "item_list": [{"type": 1, "text_item": {"text": "给我一份总结"}}],
            }
            for n in (1, 2)
        ]
    }
    calls = []

    async def request(http, method, url, **kwargs):
        """回放两条消息并记录每次发往微信的请求数据。"""
        action = url.rsplit("/", 1)[-1]
        calls.append((action, kwargs["json"]))
        return {
            "getupdates": data,
            "getconfig": {"typing_ticket": "typing-token"},
            "sendtyping": {},
            "getuploadurl": {"upload_param": "upload_token"},
            "sendmessage": {},
        }[action]

    upload = AsyncMock(return_value="cdn_token")
    monkeypatch.setattr(wechat, "request_json", request)
    monkeypatch.setattr(wechat, "_upload", upload)
    on_ready = AsyncMock()
    received = []

    async def receive(message):
        """读取第二条事件后，通过第一条的回复函数发送文件。"""
        received.append(message)
        if len(received) == 2:
            await received[0].typing(True)
            await received[0].typing(False)
            await received[0].reply_file(IncomingFile("summary.txt", "总结".encode(), "text/plain"))
            raise StopAsyncIteration

    with pytest.raises(StopAsyncIteration):
        await wechat.listen(object(), {"bot_token": "wechat-token"}, receive, on_ready)
    on_ready.assert_awaited_once()
    assert [name for name, _ in calls] == [
        "getupdates",
        "getconfig",
        "sendtyping",
        "getconfig",
        "sendtyping",
        "getuploadurl",
        "sendmessage",
    ]
    assert calls[1][1]["context_token"] == calls[3][1]["context_token"] == "context-1"
    assert calls[2][1]["typing_ticket"] == calls[4][1]["typing_ticket"] == "typing-token"
    assert [calls[index][1]["status"] for index in (2, 4)] == [1, 2]
    plaintext = "总结".encode()
    assert calls[5][1]["rawfilemd5"] == hashlib.md5(plaintext, usedforsecurity=False).hexdigest()
    assert upload.await_args.args[-1] != plaintext
    message = calls[6][1]["msg"]
    assert (message["to_user_id"], message["context_token"]) == ("friend", "context-1")
    assert message["item_list"][0]["file_item"]["media"]["encrypt_query_param"] == "cdn_token"


@pytest.mark.asyncio
async def test_feishu_qr_poll_accepts_oauth_pending_status():
    """飞书设备授权的 HTTP 400 可携带有效的等待状态。"""

    class Provider:
        """返回带 OAuth 错误对象的飞书模拟响应。"""

        status = 400
        json = AsyncMock(return_value={"error": "authorization_pending"})

        @asynccontextmanager
        async def post(self, url, **kwargs):
            """确认轮询使用设备授权地址和私有设备码。"""
            assert url == "https://accounts.feishu.cn/oauth/v1/app/registration"
            assert kwargs["data"] == {"action": "poll", "device_code": "private_device_code"}
            yield self

    result = await feishu.poll_registration(Provider(), {"code": "private_device_code", "next_poll": 0, "interval": 5})
    assert result == ("pending", {})
