from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from websockets.asyncio.server import serve

from muse_connect.channels import dingtalk, discord
from muse_connect.channels.dingtalk import DingTalkAdapter
from muse_connect.channels.discord import DiscordAdapter
from muse_connect.config import Settings
from muse_connect.models import Attachment, AttachmentKind, ChannelType, ChatScope, OutboundMessage
from muse_connect.proxy import ProxyManager, ProxyRequiredError

_DINGTALK_API = "https://api.dingtalk.com/v1.0"
_DISCORD_API = "https://discord.com/api/v10"
_BOT_TOPIC = "/v1.0/im/bot/messages/get"
_DT_SECRET = "unit-dingtalk-client-secret"
_DC_TOKEN = "unit-discord-bot-token"
_WEBHOOK = "https://oapi.dingtalk.com/robot/sendBySession?session=unit-session-secret"
_PROXY = "http://unit-user:unit-proxy-secret@proxy.example:8080"
_TIMEOUT = 5
_PNG = b"\x89PNG\r\n\x1a\nfixture"
_PDF = b"%PDF-1.7 fixture"
_MP4 = b"\x00\x00\x00\x18ftypmp42 fixture"
_SIGNED_MEDIA = "https://files.dingtalk.example/media?signature=unit-dt-download-secret"


def _settings(tmp_path, **values):
    return Settings(
        _env_file=None,
        **{
            "MUSE_CONNECT_DATA_DIR": tmp_path,
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "MUSE_PROXY": "",
            "NO_PROXY": "localhost,127.0.0.1,::1",
            "PROXY_ENABLED": False,
            "PROXY_ONLY": False,
            "DINGTALK_ENABLED": True,
            "DINGTALK_CLIENT_ID": "unit-app",
            "DINGTALK_CLIENT_SECRET": _DT_SECRET,
            "DINGTALK_ROBOT_CODE": "",
            "DISCORD_ENABLED": True,
            "DISCORD_BOT_TOKEN": _DC_TOKEN,
            **values,
        },
    )


@pytest.fixture
def mock_http(monkeypatch):
    real_client = httpx.AsyncClient

    def install(handler):
        requests = []
        clients = []

        def record(request):
            requests.append(request)
            return handler(request)

        def client(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            route = kwargs.pop("proxy")
            instance = real_client(transport=httpx.MockTransport(record), **kwargs)
            clients.append((route, instance))
            return instance

        monkeypatch.setattr(httpx, "AsyncClient", client)
        return requests, clients

    return install


@asynccontextmanager
async def _ws_server():
    connections = asyncio.Queue()
    server_log = logging.Logger("test.mock_gateway")
    server_log.disabled = True

    async def accept(socket):
        connections.put_nowait(socket)
        await socket.wait_closed()

    async with serve(accept, "127.0.0.1", 0, logger=server_log) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}", connections


@asynccontextmanager
async def _started(adapter):
    await adapter.start()
    try:
        yield adapter
    finally:
        await adapter.stop()


async def _next(queue):
    return await asyncio.wait_for(queue.get(), _TIMEOUT)


async def _receive(socket):
    return json.loads(await asyncio.wait_for(socket.recv(), _TIMEOUT))


async def _eventually(check):
    async with asyncio.timeout(_TIMEOUT):
        while not check():
            await asyncio.sleep(0.01)


def _outbound(channel, chat_id, *, text="hello", scope=ChatScope.PRIVATE, **kwargs):
    return OutboundMessage(channel=channel, chat_id=chat_id, scope=scope, text=text, **kwargs)


def _dt_message(**overrides):
    return {
        "conversationType": "1",
        "senderStaffId": "staff-1",
        "senderId": "open-1",
        "senderNick": "Alice",
        "conversationId": "different-from-staff-1",
        "msgId": "dm-1",
        "msgtype": "text",
        "text": {"content": " private hello "},
        **overrides,
    }


async def _dt_frame(socket, message_id, data, *, topic=_BOT_TOPIC, kind="CALLBACK"):
    await socket.send(
        json.dumps(
            {
                "type": kind,
                "headers": {"topic": topic, "messageId": message_id},
                "data": data,
            }
        )
    )


def _dt_ack(message_id, data="{}"):
    return {
        "code": 200,
        "headers": {"contentType": "application/json", "messageId": message_id},
        "message": "OK",
        "data": data,
    }


async def test_dingtalk_stream_ack_ping_dm_group_and_reconnect(tmp_path, mock_http, caplog):
    caplog.set_level(logging.DEBUG)
    ticket = "unit-ws-secret+/&="
    async with _ws_server() as (endpoint, connections):

        def http(request):
            if str(request.url) == _WEBHOOK:
                assert request.headers.get("x-acs-dingtalk-access-token") is None
                return httpx.Response(200, json={"errcode": 0})
            assert str(request.url) == f"{_DINGTALK_API}/gateway/connections/open"
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "clientId": "unit-app",
                "clientSecret": _DT_SECRET,
                "subscriptions": [{"type": "CALLBACK", "topic": _BOT_TOPIC}],
                "ua": "MuseConnect/0.5",
            }
            return httpx.Response(
                200, json={"endpoint": f"{endpoint}/connect?region=z", "ticket": ticket}
            )

        requests, clients = mock_http(http)
        adapter = DingTalkAdapter(_settings(tmp_path))
        incoming = asyncio.Queue()
        release_dm = asyncio.Event()

        async def handle(message):
            incoming.put_nowait(message)
            if message.message_id == "dm-1":
                await release_dm.wait()

        adapter.set_inbound_handler(handle)
        async with _started(adapter):
            socket = await _next(connections)
            path = urlsplit(socket.request.path)
            assert path.path == "/connect"
            assert parse_qs(path.query) == {"region": ["z"], "ticket": [ticket]}
            await _eventually(lambda: adapter.status().connected)
            data = _dt_message(
                sessionWebhook=_WEBHOOK,
                sessionWebhookExpiredTime=int(dingtalk.time() * 1000) + 60_000,
            )
            await _dt_frame(socket, "callback-1", json.dumps(data))
            assert await _receive(socket) == _dt_ack("callback-1")
            dm = await _next(incoming)
            assert (dm.scope, dm.chat_id, dm.user_id, dm.user_name, dm.text, dm.mentioned_bot) == (
                ChatScope.PRIVATE,
                "staff-1",
                "staff-1",
                "Alice",
                "private hello",
                True,
            )
            assert "sessionWebhook" not in dm.raw
            # The first Muse turn remains blocked; ACKs must keep flowing.
            ping = '{"opaque":"echo unchanged"}'
            await _dt_frame(socket, "ping-1", ping, topic="ping", kind="SYSTEM")
            assert await _receive(socket) == _dt_ack("ping-1", ping)
            await _dt_frame(socket, "retry-1", json.dumps(data))
            assert await _receive(socket) == _dt_ack("retry-1")
            for msg_id, (text, at_list, mentioned) in enumerate(
                (
                    ("first", True, True),
                    ("@bot second", False, True),
                    ("unaddressed", False, False),
                )
            ):
                group_data = _dt_message(
                    conversationType="2",
                    conversationId="cid-group",
                    senderStaffId="",
                    msgId=f"group-{msg_id}",
                    isInAtList=at_list,
                    text={"content": text},
                )
                await _dt_frame(socket, f"group-frame-{msg_id}", json.dumps(group_data))
                assert await _receive(socket) == _dt_ack(f"group-frame-{msg_id}")
                group = await _next(incoming)
                assert group.message_id == f"group-{msg_id}"
                assert (group.scope, group.chat_id, group.user_id) == (
                    ChatScope.GROUP,
                    "cid-group",
                    "open-1",
                )
                assert (group.text, group.mentioned_bot) == (text, mentioned)
            for reply_to in (dm.message_id, None):
                await adapter.send(
                    _outbound(
                        ChannelType.DINGTALK,
                        dm.chat_id,
                        reply_to_message_id=reply_to,
                    )
                )
            assert [str(req.url) for req in requests[1:]] == [_WEBHOOK, _WEBHOOK]
            assert json.loads(requests[1].content) == {
                "msgtype": "markdown",
                "markdown": {"title": "MuseConnect", "text": "hello"},
            }
            release_dm.set()
            await _dt_frame(socket, "bye", "{}", topic="disconnect", kind="SYSTEM")
            await asyncio.wait_for(socket.wait_closed(), _TIMEOUT)
            assert socket.close_code == 1000
            second = await _next(connections)
            assert second is not socket and len(requests) == 4
            await _eventually(lambda: adapter.status().connected)
        assert second.close_code == 1000
        assert not adapter.status().connected
        assert all(client.is_closed for _, client in clients)
    for secret in (_DT_SECRET, "unit-ws-secret", "unit-session-secret"):
        assert secret not in caplog.text + adapter.status().model_dump_json()


@pytest.mark.parametrize(
    "endpoint",
    (
        "gateway.dingtalk.com:443/connect?region=z",
        "wss://gateway.dingtalk.com:443/connect?region=z",
    ),
)
def test_dingtalk_stream_url(endpoint):
    url = urlsplit(dingtalk._stream_url(endpoint, "ticket+/&="))
    assert (url.scheme, url.hostname, url.port, url.path) == (
        "wss",
        "gateway.dingtalk.com",
        443,
        "/connect",
    )
    assert parse_qs(url.query) == {"region": ["z"], "ticket": ["ticket+/&="]}


async def test_dingtalk_proactive_push_chunking_expiry_and_token_cache(
    tmp_path, monkeypatch, mock_http
):
    clock = 1000.0
    wall_clock = 1_700_000_000.0
    monkeypatch.setattr(dingtalk, "monotonic", lambda: clock)
    monkeypatch.setattr(dingtalk, "time", lambda: wall_clock)
    tokens = 0
    sends = []

    def http(request):
        nonlocal tokens
        body = json.loads(request.content)
        assert request.method == "POST"
        if request.url.path.endswith("/oauth2/accessToken"):
            assert body == {"appKey": "unit-app", "appSecret": _DT_SECRET}
            tokens += 1
            return httpx.Response(
                200, json={"accessToken": f"app-token-{tokens}", "expireIn": 3600}
            )
        assert request.headers["x-acs-dingtalk-access-token"] == f"app-token-{tokens}"
        assert body["robotCode"] == "unit-app"
        assert body["msgKey"] in ("sampleMarkdown", "sampleText")
        sends.append((request.url.path, body, json.loads(body["msgParam"])))
        return httpx.Response(200, json={"processQueryKey": f"query-{len(sends)}"})

    _, clients = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    try:
        await adapter._handle_message(
            _dt_message(
                sessionWebhook=_WEBHOOK,
                sessionWebhookExpiredTime=int(wall_clock * 1000) + 1000,
            )
        )
        wall_clock += 1
        long_text = "长" * 7601
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DINGTALK,
                    "staff-1",
                    text=long_text,
                    reply_to_message_id="dm-1",
                )
            )
            == "query-1"
        )
        assert [len(markdown["text"]) for _, _, markdown in sends] == [3800, 3800, 1]
        assert "".join(markdown["text"] for _, _, markdown in sends) == long_text
        assert all(path.endswith("/robot/oToMessages/batchSend") for path, _, _ in sends)
        assert all(body["userIds"] == ["staff-1"] for _, body, _ in sends)
        assert tokens == 1

        clock += 3600 - 121
        group = _outbound(
            ChannelType.DINGTALK,
            "cid-group",
            text="",
            scope=ChatScope.GROUP,
            attachments=[
                Attachment(
                    kind=AttachmentKind.FILE, filename="report.pdf", url="https://files.example/r"
                ),
                Attachment(
                    kind=AttachmentKind.FILE,
                    filename="draft.pdf",
                    local_path=str(tmp_path / "private" / "draft.pdf"),
                ),
            ],
        )
        assert await adapter.send(group) == "query-4"
        path, body, markdown = sends[-2]
        assert (
            path.endswith("/robot/groupMessages/send") and body["openConversationId"] == "cid-group"
        )
        assert "report.pdf" in markdown["text"] and "https://files.example/r" in markdown["text"]
        _, failure, failure_param = sends[-1]
        assert failure["msgKey"] == "sampleText"
        assert failure_param == {"content": "附件 draft.pdf 发送失败：找不到本地附件"}
        assert tokens == 1
        clock += 1
        assert await adapter.send(group) == "query-6"
        assert tokens == 2
    finally:
        await adapter.stop()
    assert all(client.is_closed for _, client in clients)


@pytest.mark.parametrize(
    ("msgtype", "fields", "kind", "content", "mime", "filename", "text"),
    [
        (
            "picture",
            {"downloadCode": "media-code"},
            AttachmentKind.IMAGE,
            _PNG,
            "image/png",
            "image.png",
            "",
        ),
        (
            "file",
            {
                "downloadCode": "media-code",
                "fileName": "..\\report.pdf",
                "fileId": 42,
                "spaceId": 17,
            },
            AttachmentKind.FILE,
            _PDF,
            "application/pdf",
            "report.pdf",
            "",
        ),
        (
            "audio",
            {"downloadCode": "media-code", "duration": 1250},
            AttachmentKind.VOICE,
            b"OggS fixture",
            "audio/ogg",
            "voice.ogg",
            "",
        ),
        (
            "video",
            {"downloadCode": "media-code", "duration": "2000", "videoType": "mp4"},
            AttachmentKind.VIDEO,
            _MP4,
            "video/mp4",
            "video.mp4",
            "",
        ),
        (
            "richText",
            {
                "richText": [
                    {"text": "before "},
                    {"type": "picture", "pictureDownloadCode": "media-code"},
                    {"text": "after"},
                ]
            },
            AttachmentKind.IMAGE,
            _PNG,
            "image/png",
            "image.png",
            "before after",
        ),
    ],
)
async def test_dingtalk_downloads_inbound_media(
    tmp_path,
    mock_http,
    caplog,
    msgtype,
    fields,
    kind,
    content,
    mime,
    filename,
    text,
):
    caplog.set_level(logging.DEBUG)
    callback_code = "receiving-robot" if msgtype in ("richText", "video") else None

    def http(request):
        if request.url.path.endswith("/oauth2/accessToken"):
            return httpx.Response(200, json={"accessToken": "media-access-token", "expireIn": 3600})
        if request.url.path.endswith("/robot/messageFiles/download"):
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "downloadCode": "media-code",
                "robotCode": callback_code or "media-robot",
            }
            assert request.headers["x-acs-dingtalk-access-token"] == "media-access-token"
            # The official legacy response shows an OSS URL with an http scheme.
            return httpx.Response(
                200, json={"downloadUrl": _SIGNED_MEDIA.replace("https://", "http://")}
            )
        assert request.method == "GET" and str(request.url) == _SIGNED_MEDIA
        assert "x-acs-dingtalk-access-token" not in request.headers
        return httpx.Response(
            200, content=content, headers={"Content-Type": "application/octet-stream"}
        )

    requests, clients = mock_http(http)
    settings = _settings(
        tmp_path,
        DINGTALK_ROBOT_CODE="media-robot",
        HTTPS_PROXY=_PROXY,
        PROXY_ENABLED=True,
        NO_PROXY="files.dingtalk.example",
    )
    adapter = DingTalkAdapter(settings)
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    try:
        await adapter._handle_message(
            _dt_message(
                msgtype=msgtype,
                text={},
                robotCode=callback_code,
                content=json.dumps(fields) if callback_code else fields,
            ),
        )
        message = await _next(inbound)
        (attachment,) = message.attachments
        assert (attachment.kind, attachment.mime_type, attachment.filename) == (
            kind,
            mime,
            filename,
        )
        assert message.text == text
        assert message.is_voice_input == (kind == AttachmentKind.VOICE)
        path = Path(attachment.local_path)
        assert path.parent == settings.media_dir
        assert path.read_bytes() == content and attachment.size_bytes == len(content)
        assert attachment.source_ref == (str(fields["fileId"]) if "fileId" in fields else None)
        if "duration" in fields:
            assert attachment.duration_sec == int(fields["duration"]) / 1000
        assert len(requests) == 3 and [route for route, _ in clients] == [_PROXY, None]
    finally:
        await adapter.stop()
    assert "unit-dt-download-secret" not in caplog.text


async def test_dingtalk_callback_dedup_window(tmp_path):
    adapter = DingTalkAdapter(_settings(tmp_path))
    seen = []

    async def record(message):
        seen.append(message.message_id)

    adapter.set_inbound_handler(record)
    for index in range(501):
        await adapter._handle_message(_dt_message(msgId=str(index)))
    await adapter._handle_message(_dt_message(msgId="500"))
    await adapter._handle_message(_dt_message(msgId="0"))
    assert seen == [str(index) for index in range(501)] + ["0"]


_DT_ACCESS = "unit-dingtalk-access-token"


def _dt_token():
    return httpx.Response(200, json={"accessToken": _DT_ACCESS, "expireIn": 3600})


def _dt_webhook():
    return {
        "sessionWebhook": _WEBHOOK,
        "sessionWebhookExpiredTime": int(dingtalk.time() * 1000) + 60_000,
    }


def _local_attachment(folder, name, content, kind, **kwargs):
    path = folder / name
    path.write_bytes(content)
    return Attachment(kind=kind, filename=name, local_path=str(path), **kwargs)


class _MediaStream(httpx.AsyncByteStream):
    def __init__(self, *, interrupted):
        self.interrupted = interrupted

    async def __aiter__(self):
        yield b"x" * (64 * 1024)
        if self.interrupted:
            raise httpx.ReadError(f"unsafe download error: {_SIGNED_MEDIA}")
        yield b"y" * 16


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("permission", "企业内机器人发送消息权限"),
        ("expired", "下载码已失效"),
        ("signed-url", "HTTP 403"),
        ("missing-code", "未提供附件下载码"),
        ("interrupted", "ReadError"),
        ("oversize", "超过下载大小限制"),
    ],
)
async def test_dingtalk_inbound_media_failure_is_visible_and_redacted(
    tmp_path,
    monkeypatch,
    mock_http,
    caplog,
    failure,
    reason,
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(dingtalk, "_MAX_DOWNLOAD_BYTES", 64 * 1024 + 4)
    unsafe = f"unit-message-content {_SIGNED_MEDIA} {_DT_ACCESS}"

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path.endswith("/messageFiles/download"):
            if failure == "permission":
                return httpx.Response(
                    403, json={"code": "Forbidden.AccessDenied", "message": unsafe}
                )
            if failure == "expired":
                return httpx.Response(
                    400,
                    json={"code": "invalidParameter.robotCode.downloadCode", "message": unsafe},
                )
            return httpx.Response(200, json={"downloadUrl": _SIGNED_MEDIA})
        assert str(request.url) == _SIGNED_MEDIA
        if failure == "signed-url":
            return httpx.Response(403, text=unsafe)
        return httpx.Response(200, stream=_MediaStream(interrupted=failure == "interrupted"))

    requests, _ = mock_http(http)
    settings = _settings(tmp_path)
    adapter = DingTalkAdapter(settings)
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    try:
        await adapter._handle_message(
            _dt_message(
                msgtype="audio",
                text={"content": "unit-message-content"},
                content={} if failure == "missing-code" else {"downloadCode": "unit-code-secret"},
            ),
        )
        message = await _next(inbound)
        assert message.text.startswith("unit-message-content\n[附件下载失败：")
        assert reason in message.text and reason in caplog.text
        assert not message.attachments and not message.is_voice_input
        assert not list(settings.media_dir.glob("*"))
        if failure == "missing-code":
            assert not requests
    finally:
        await adapter.stop()
    for secret in ("unit-message-content", _DT_ACCESS, _SIGNED_MEDIA, "unit-code-secret"):
        assert secret not in caplog.text
    for secret in (_DT_ACCESS, _SIGNED_MEDIA, "unit-code-secret"):
        assert secret not in message.text


@pytest.mark.parametrize("allowed", (True, False))
async def test_dingtalk_file_callback_with_only_dingtalk_drive_ids(tmp_path, mock_http, allowed):
    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.method == "POST":
            assert request.url.path == "/v1.0/storage/spaces/17/dentries/42/downloadInfos/query"
            assert dict(request.url.params) == {"unionId": "staff-union"}
            assert request.headers["x-acs-dingtalk-access-token"] == _DT_ACCESS
            if not allowed:
                return httpx.Response(403, json={"code": "Forbidden.AccessDenied"})
            return httpx.Response(
                200,
                json={
                    "protocol": "HEADER_SIGNATURE",
                    "headerSignatureInfo": {
                        "resourceUrls": [_SIGNED_MEDIA],
                        "headers": {"Authorization": "signed-file"},
                    },
                },
            )
        assert str(request.url) == _SIGNED_MEDIA
        assert request.headers["Authorization"] == "signed-file"
        assert "x-acs-dingtalk-access-token" not in request.headers
        return httpx.Response(200, content=_PDF)

    mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    try:
        await adapter._handle_message(
            _dt_message(
                msgtype="file",
                text={},
                senderUnionId="staff-union",
                content=json.dumps({"spaceId": 17, "fileId": 42, "fileName": "资料.pdf"}),
            ),
        )
        message = await _next(inbound)
        if allowed:
            (file,) = message.attachments
            assert file.filename == "资料.pdf" and file.source_ref == "42"
            assert Path(file.local_path).read_bytes() == _PDF
        else:
            assert not message.attachments
            assert "企业存储文件下载信息读权限" in message.text
    finally:
        await adapter.stop()


@pytest.mark.parametrize(
    ("quote_fields", "expected_id", "expected_sender", "expected_text", "expected_kind"),
    [
        (
            {
                "text": {
                    "content": "这个呢？",
                    "isReplyMsg": True,
                    "repliedMsg": {
                        "msgType": "text",
                        "msgId": "quoted-text",
                        "senderNick": "原作者",
                        "content": {"text": "上一条正文"},
                    },
                }
            },
            "quoted-text",
            "原作者",
            "上一条正文",
            None,
        ),
        (
            {
                "text": {
                    "content": "这个呢？",
                    "isReplyMsg": True,
                    "repliedMsg": {
                        "msgType": "picture",
                        "msgId": "quoted-picture",
                        "senderNick": "原作者",
                        "content": json.dumps(
                            {"pictureDownloadCode": "quote-code", "text": "效果图"}
                        ),
                    },
                }
            },
            "quoted-picture",
            "原作者",
            "[图片] 效果图",
            AttachmentKind.IMAGE,
        ),
        (
            {
                "msgtype": "richText",
                "text": {},
                "content": json.dumps(
                    {
                        "richText": [{"text": "这个呢？"}],
                        "isReplyMsg": True,
                        "originalMsgId": "quoted-file",
                        "repliedMsg": json.dumps(
                            {
                                "msgtype": "file",
                                "senderId": "author-id",
                                "content": {"downloadCode": "quote-code", "fileName": "资料.pdf"},
                            }
                        ),
                    }
                ),
            },
            "quoted-file",
            "author-id",
            "[文件：资料.pdf]",
            AttachmentKind.FILE,
        ),
        (
            {
                "text": {"content": "这个呢？"},
                "quoteMessage": {
                    "msgType": "video",
                    "messageId": "quoted-video",
                    "senderName": "原作者",
                    "content": {"downloadCode": "quote-code", "videoType": "mp4"},
                },
            },
            "quoted-video",
            "原作者",
            "[视频]",
            AttachmentKind.VIDEO,
        ),
        (
            {
                "text": {
                    "content": "这个呢？",
                    "repliedMsg": {
                        "msgType": "richText",
                        "msgId": "quoted-rich",
                        "senderNick": "原作者",
                        "content": {
                            "richText": [
                                {"text": "看图"},
                                {"type": "picture", "downloadCode": "quote-code"},
                            ]
                        },
                    },
                }
            },
            "quoted-rich",
            "原作者",
            "看图[图片]",
            AttachmentKind.IMAGE,
        ),
    ],
)
async def test_dingtalk_quotes_stream_payloads(
    tmp_path,
    mock_http,
    quote_fields,
    expected_id,
    expected_sender,
    expected_text,
    expected_kind,
):
    contents = {AttachmentKind.IMAGE: _PNG, AttachmentKind.FILE: _PDF, AttachmentKind.VIDEO: _MP4}

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path.endswith("/messageFiles/download"):
            assert json.loads(request.content) == {
                "robotCode": "callback",
                "downloadCode": "quote-code",
            }
            return httpx.Response(200, json={"downloadUrl": _SIGNED_MEDIA})
        return httpx.Response(200, content=contents[expected_kind])

    requests, _ = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    try:
        await adapter._handle_message(_dt_message(robotCode="callback", **quote_fields))
        message = await _next(inbound)
        assert message.text == "这个呢？"
        assert (message.reply_to_message_id, message.reply_to_sender, message.reply_to_text) == (
            expected_id,
            expected_sender,
            expected_text,
        )
        if expected_kind:
            (quoted,) = message.attachments
            assert quoted.kind == expected_kind
            assert Path(quoted.local_path).read_bytes() == contents[expected_kind]
        else:
            assert not message.attachments and not requests
    finally:
        await adapter.stop()


async def test_dingtalk_quote_cache_restores_local_media_and_stays_in_chat(
    tmp_path,
    monkeypatch,
    mock_http,
):
    now = 1000.0
    monkeypatch.setattr(dingtalk, "monotonic", lambda: now)

    def http(request):
        if str(request.url) == _WEBHOOK:
            return httpx.Response(200, json={"errcode": 0, "messageId": "bot-text"})
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path.endswith("/messageFiles/download"):
            return httpx.Response(200, json={"downloadUrl": _SIGNED_MEDIA})
        if str(request.url) == _SIGNED_MEDIA:
            return httpx.Response(200, content=_PNG)
        if request.url.path == "/media/upload":
            return httpx.Response(200, json={"errcode": 0, "media_id": "@report"})
        assert json.loads(request.content)["msgKey"] == "sampleFile"
        return httpx.Response(
            200,
            json={"processQueryKey": "bot-process", "msgId": "bot-file"},
        )

    requests, _ = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    local_pdf = _local_attachment(
        tmp_path, "报告.pdf", _PDF, AttachmentKind.FILE, url=_SIGNED_MEDIA
    )

    async def quote_message(original_id, query_id, **overrides):
        await adapter._handle_message(
            _dt_message(
                msgId=query_id,
                text={"content": "继续", "isReplyMsg": True, "originalMsgId": original_id},
                **overrides,
            )
        )
        return await _next(inbound)

    try:
        await adapter._handle_message(
            _dt_message(
                msgtype="picture",
                msgId="user-pic",
                content={"downloadCode": "known-code"},
                text={},
                **_dt_webhook(),
            ),
        )
        original = await _next(inbound)
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DINGTALK, "staff-1", text="以前的答复", attachments=[local_pdf]
                ),
            )
            == "bot-text"
        )
        before_quotes = len(requests)
        quoted_pic = await quote_message("user-pic", "reply-1")
        assert quoted_pic.reply_to_sender == "Alice" and quoted_pic.reply_to_text == "[图片]"
        assert quoted_pic.attachments == original.attachments
        quoted_text = await quote_message("bot-text", "reply-2")
        assert quoted_text.reply_to_sender == "Muse" and quoted_text.reply_to_text == "以前的答复"
        quoted_file = await quote_message("bot-file", "reply-3")
        assert (
            quoted_file.reply_to_sender == "Muse"
            and quoted_file.reply_to_text == "[文件：报告.pdf]"
        )
        assert quoted_file.attachments == [local_pdf.model_copy(update={"url": None})]
        alias = await quote_message("bot-process", "reply-alias")
        assert alias.attachments == quoted_file.attachments
        await adapter._handle_message(
            _dt_message(
                msgId="reply-with-two-ids",
                originalMsgId="bot-file",
                text={
                    "content": "继续",
                    "repliedMsg": {"msgId": "other-quote-id", "msgType": "file"},
                },
            ),
        )
        alias = await _next(inbound)
        assert (
            alias.reply_to_message_id == "bot-file" and alias.attachments == quoted_file.attachments
        )

        other_dm = await quote_message("bot-text", "reply-4", senderStaffId="staff-2")
        other_scope = await quote_message(
            "user-pic",
            "reply-5",
            conversationType="2",
            conversationId="staff-1",
        )
        for miss in (other_dm, other_scope):
            assert miss.reply_to_text == "[原消息内容未提供]" and not miss.attachments
        now += 24 * 60 * 60
        expired = await quote_message("bot-text", "reply-6")
        assert expired.reply_to_text == "[原消息内容未提供]" and not expired.attachments
        assert len(requests) == before_quotes
    finally:
        await adapter.stop()


async def test_dingtalk_quote_cache_evicts_oldest_entries(tmp_path):
    adapter = DingTalkAdapter(_settings(tmp_path))
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    for index in range(201):
        await adapter._handle_message(_dt_message(msgId=f"m-{index}", text={"content": str(index)}))
        await _next(inbound)
    for original, expected in (("m-0", "[原消息内容未提供]"), ("m-200", "200")):
        await adapter._handle_message(
            _dt_message(
                msgId=f"reply-{original}",
                text={"content": "继续", "isReplyMsg": True, "originalMsgId": original},
            ),
        )
        assert (await _next(inbound)).reply_to_text == expected


def _uploaded_media(request):
    form = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode() + request.content
    )
    (part,) = form.iter_parts()
    assert part.get_param("name", header="Content-Disposition") == "media"
    return part.get_filename(), part.get_payload(decode=True)


@pytest.mark.parametrize(
    ("scope", "has_cover"),
    [(ChatScope.PRIVATE, True), (ChatScope.GROUP, True), (ChatScope.GROUP, False)],
)
async def test_dingtalk_delivers_ordered_text_and_outbound_media(
    tmp_path,
    monkeypatch,
    mock_http,
    caplog,
    scope,
    has_cover,
):
    caplog.set_level(logging.DEBUG)
    private = scope == ChatScope.PRIVATE
    chat_id = "staff-1" if private else "cid-group"
    target = {"userIds": [chat_id]} if private else {"openConversationId": chat_id}
    suffix = "/oToMessages/batchSend" if private else "/groupMessages/send"
    events = []
    cover, audio = b"\xff\xd8\xff thumbnail", b"ID3 fixture voice"

    async def media_tool(program, *args):
        assert "-protocol_whitelist" in args and "file" in args
        if program == "ffmpeg":
            assert Path(args[args.index("-i") + 1]).name == "视频.mp4"
            return cover if has_cover else b""
        assert program == "ffprobe" and Path(args[-1]).name == "语音.mp3"
        return b"1.25\n"

    monkeypatch.setattr(dingtalk, "_media_tool", media_tool)

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path == "/media/upload":
            assert request.method == "POST" and request.url.host == "oapi.dingtalk.com"
            assert request.url.params["access_token"] == _DT_ACCESS
            assert "x-acs-dingtalk-access-token" not in request.headers
            name, binary = _uploaded_media(request)
            events.append(("upload", request.url.params["type"], name, binary))
            return httpx.Response(200, json={"errcode": 0, "media_id": f"@{name}"})
        body = json.loads(request.content)
        if str(request.url) == _WEBHOOK:
            assert private and body["msgtype"] == "markdown"
            events.append(("text", body["markdown"]["text"]))
            return httpx.Response(200, json={"errcode": 0, "messageId": f"id-{len(events)}"})
        assert request.url.path == f"/v1.0/robot{suffix}"
        assert request.headers["x-acs-dingtalk-access-token"] == _DT_ACCESS
        assert body.pop("robotCode") == "configured-robot"
        key, param = body.pop("msgKey"), json.loads(body.pop("msgParam"))
        assert body == target
        events.append(("text", param["text"]) if key == "sampleMarkdown" else (key, param))
        return httpx.Response(200, json={"processQueryKey": f"id-{len(events)}"})

    requests, clients = mock_http(http)
    adapter = DingTalkAdapter(
        _settings(
            tmp_path,
            DINGTALK_ROBOT_CODE="configured-robot",
            HTTPS_PROXY=_PROXY,
            PROXY_ENABLED=True,
            PROXY_ONLY=True,
        )
    )
    text = "第一条答复" + "字" * 3800
    try:
        if private:
            await adapter._handle_message(_dt_message(**_dt_webhook()))
        attachments = [
            _local_attachment(tmp_path, "图.png", _PNG, AttachmentKind.IMAGE),
            _local_attachment(tmp_path, "资料.pdf", _PDF, AttachmentKind.FILE),
            _local_attachment(tmp_path, "语音.mp3", audio, AttachmentKind.VOICE),
            _local_attachment(tmp_path, "视频.mp4", _MP4, AttachmentKind.VIDEO, duration_sec=8),
        ]
        assert adapter.split_assistant_messages is True
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DINGTALK,
                    chat_id,
                    scope=scope,
                    text=text,
                    attachments=attachments,
                )
            )
            == "id-1"
        )
        await adapter.send(_outbound(ChannelType.DINGTALK, chat_id, scope=scope, text="第二条答复"))
        expected_video = (
            [
                ("upload", "image", "cover.jpg", cover),
                (
                    "sampleVideo",
                    {
                        "videoMediaId": "@视频.mp4",
                        "videoType": "mp4",
                        "picMediaId": "@cover.jpg",
                        "duration": "8",
                    },
                ),
            ]
            if has_cover
            else [
                ("sampleFile", {"mediaId": "@视频.mp4", "fileName": "视频.mp4", "fileType": "mp4"}),
            ]
        )
        assert events == [
            ("text", text[:3800]),
            ("text", text[3800:]),
            ("upload", "image", "图.png", _PNG),
            ("sampleImageMsg", {"photoURL": "@图.png"}),
            ("upload", "file", "资料.pdf", _PDF),
            ("sampleFile", {"mediaId": "@资料.pdf", "fileName": "资料.pdf", "fileType": "pdf"}),
            ("upload", "voice", "语音.mp3", audio),
            ("sampleAudio", {"mediaId": "@语音.mp3", "duration": "1250"}),
            ("upload", "video", "视频.mp4", _MP4),
            *expected_video,
            ("text", "第二条答复"),
        ]
        assert sum(req.url.path.endswith("/accessToken") for req in requests) == 1
        assert [route for route, _ in clients] == [_PROXY]
    finally:
        await adapter.stop()
    for secret in (
        _DT_ACCESS,
        "第一条答复",
        "第二条答复",
        "unit-session-secret",
        "unit-proxy-secret",
    ):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("oversize", "超过钉钉上传限制（2 MB）"),
        ("upload", "错误码 40006"),
        ("permission", "企业内机器人发送消息权限"),
        ("signed-link", "缺少本地附件"),
    ],
)
async def test_dingtalk_reports_outbound_attachment_failures(
    tmp_path,
    mock_http,
    caplog,
    failure,
    reason,
):
    caplog.set_level(logging.DEBUG)
    unsafe = f"{_DT_SECRET} {_DT_ACCESS} {_SIGNED_MEDIA} unit-message-content"

    def http(request):
        if str(request.url) == _WEBHOOK:
            return httpx.Response(200, json={"errcode": 0})
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path == "/media/upload":
            if failure == "upload":
                return httpx.Response(200, json={"errcode": 40006, "errmsg": unsafe})
            return httpx.Response(200, json={"errcode": 0, "media_id": "@fixture-media"})
        assert failure == "permission" and request.url.path.endswith("/oToMessages/batchSend")
        return httpx.Response(400, json={"code": "auth.error", "message": unsafe})

    requests, _ = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    if failure == "oversize":
        attachment = _local_attachment(
            tmp_path,
            "语音.mp3",
            b"x" * (2 * 1024 * 1024 + 1),
            AttachmentKind.VOICE,
            duration_sec=1,
        )
    elif failure == "signed-link":
        attachment = Attachment(kind=AttachmentKind.IMAGE, filename="图.png", url=_SIGNED_MEDIA)
    else:
        attachment = _local_attachment(tmp_path, "图.png", _PNG, AttachmentKind.IMAGE)
    try:
        await adapter._handle_message(_dt_message(**_dt_webhook()))
        await adapter.send(
            _outbound(
                ChannelType.DINGTALK,
                "staff-1",
                text="unit-message-content",
                attachments=[attachment],
            )
        )
        first, notice = [json.loads(req.content) for req in requests if str(req.url) == _WEBHOOK]
        assert first["markdown"]["text"] == "unit-message-content"
        assert notice["msgtype"] == "text"
        assert notice["text"]["content"].startswith(f"附件 {attachment.filename} 发送失败：")
        assert reason in notice["text"]["content"]
        if failure in ("oversize", "signed-link"):
            assert len(requests) == 2
        for secret in (_DT_SECRET, _DT_ACCESS, _SIGNED_MEDIA, "unit-message-content"):
            assert secret not in caplog.text + notice["text"]["content"]
    finally:
        await adapter.stop()


async def test_dingtalk_media_upload_token_compatibility(tmp_path, mock_http, caplog):
    caplog.set_level(logging.DEBUG)
    old_token = "unit-legacy-media-token"

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path == "/media/upload":
            if request.url.params["access_token"] == _DT_ACCESS:
                return httpx.Response(
                    200, json={"errcode": "40014", "errmsg": request.url.query.decode()}
                )
            assert request.url.params["access_token"] == old_token
            return httpx.Response(200, json={"errcode": 0, "media_id": "@legacy"})
        if request.url.path == "/gettoken":
            assert request.method == "GET" and request.url.host == "oapi.dingtalk.com"
            assert dict(request.url.params) == {"appkey": "unit-app", "appsecret": _DT_SECRET}
            return httpx.Response(
                200, json={"errcode": 0, "access_token": old_token, "expires_in": 7200}
            )
        assert request.url.path.endswith("/oToMessages/batchSend")
        assert request.headers["x-acs-dingtalk-access-token"] == _DT_ACCESS
        assert json.loads(json.loads(request.content)["msgParam"]) == {"photoURL": "@legacy"}
        return httpx.Response(200, json={"processQueryKey": "sent"})

    requests, _ = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    blob = _local_attachment(tmp_path, "图.png", _PNG, AttachmentKind.IMAGE)
    try:
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DINGTALK,
                    "staff-1",
                    text="",
                    attachments=[blob, blob],
                )
            )
            == "sent"
        )
        assert [req.url.path.rsplit("/", 1)[-1] for req in requests] == [
            "accessToken",
            "upload",
            "gettoken",
            "upload",
            "batchSend",
            "upload",
            "batchSend",
        ]
    finally:
        await adapter.stop()
    for secret in (_DT_SECRET, _DT_ACCESS, old_token):
        assert secret not in caplog.text


@pytest.mark.parametrize("scope", (ChatScope.PRIVATE, ChatScope.GROUP))
async def test_dingtalk_openapi_progress_is_recalled_before_the_answer(tmp_path, mock_http, scope):
    visible = {}
    private = scope == ChatScope.PRIVATE
    chat_id = "staff-1" if private else "cid-group"
    send_route = "oToMessages/batchSend" if private else "groupMessages/send"
    recall_route = "otoMessages/batchRecall" if private else "groupMessages/recall"
    progress = "Muse 正在思考…"

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        body = json.loads(request.content)
        if str(request.url) == _WEBHOOK:
            visible["answer"] = body["markdown"]["text"]
            return httpx.Response(200, json={"errcode": 0, "messageId": "answer"})
        assert request.headers["x-acs-dingtalk-access-token"] == _DT_ACCESS
        assert body.pop("robotCode") == "configured"
        if request.url.path == f"/v1.0/robot/{send_route}":
            assert body.pop("msgKey") == "sampleText"
            assert json.loads(body.pop("msgParam")) == {"content": progress}
            assert body == ({"userIds": [chat_id]} if private else {"openConversationId": chat_id})
            visible["progress-id"] = progress
            return httpx.Response(200, json={"processQueryKey": "progress-id"})
        assert request.url.path == f"/v1.0/robot/{recall_route}"
        assert body.pop("processQueryKeys") == ["progress-id"]
        assert body == ({} if private else {"openConversationId": chat_id})
        visible.pop("progress-id")
        return httpx.Response(200, json={"successResult": ["progress-id"], "failedResult": {}})

    requests, _ = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path, DINGTALK_ROBOT_CODE="configured"))
    try:
        await adapter._handle_message(
            _dt_message(
                conversationType="1" if private else "2",
                conversationId=chat_id,
                **_dt_webhook(),
            )
        )
        progress_id = await adapter.send_progress(
            chat_id, progress, scope=scope, reply_to_message_id="dm-1"
        )
        assert progress_id == "progress-id" and visible == {progress_id: progress}
        assert not await adapter.edit_progress(chat_id, progress_id, "思考详情", scope=scope)
        assert not await adapter.delete_message("another-chat", progress_id)
        assert await adapter.delete_message(chat_id, progress_id)
        assert not await adapter.delete_message(chat_id, progress_id)
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DINGTALK,
                    chat_id,
                    scope=scope,
                    text="答案",
                )
            )
            == "answer"
        )
        assert visible == {"answer": "答案"}
        assert [req.url.path for req in requests] == [
            "/v1.0/oauth2/accessToken",
            f"/v1.0/robot/{send_route}",
            f"/v1.0/robot/{recall_route}",
            "/robot/sendBySession",
        ]
    finally:
        await adapter.stop()


@pytest.mark.parametrize("failure", ("send", "no-key", "recall-http", "recall-result"))
async def test_dingtalk_progress_graceful_degradation(tmp_path, mock_http, caplog, failure):
    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if str(request.url) == _WEBHOOK:
            assert json.loads(request.content)["markdown"]["text"] == "答案"
            return httpx.Response(200, json={"errcode": 0, "messageId": "answer"})
        if request.url.path.endswith("/batchSend"):
            if failure == "send":
                return httpx.Response(
                    403, json={"code": "Forbidden.AccessDenied", "message": _DT_ACCESS}
                )
            if failure == "no-key":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"processQueryKey": "progress"})
        if failure == "recall-http":
            raise httpx.ReadTimeout(f"secret: {_DT_ACCESS}")
        assert failure == "recall-result"
        return httpx.Response(
            200, json={"successResult": [], "failedResult": {"progress": _DT_ACCESS}}
        )

    requests, _ = mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    try:
        await adapter._handle_message(_dt_message(**_dt_webhook()))
        progress_id = await adapter.send_progress("staff-1", "Muse 正在思考…")
        if failure in ("send", "no-key"):
            assert progress_id is None
        else:
            assert progress_id == "progress"
            assert not await adapter.delete_message("staff-1", progress_id)
        if failure != "send":
            before = len(requests)
            assert await adapter.send_progress("staff-1", "Muse 正在思考…") is None
            assert len(requests) == before
        assert (
            await adapter.send(_outbound(ChannelType.DINGTALK, "staff-1", text="答案")) == "answer"
        )
        assert [str(req.url) for req in requests if req.url.host == "oapi.dingtalk.com"] == [
            _WEBHOOK
        ]
        assert not caplog.text
    finally:
        await adapter.stop()


@pytest.mark.parametrize(
    ("status", "payload", "persistent"),
    [
        (429, {}, False),
        (400, {"code": "Throttling"}, False),
        (403, {"code": "Forbidden.AccessDenied.QpsLimitForApi"}, True),
        (200, {"flowControlledStaffIdList": ["staff-1"]}, False),
    ],
)
async def test_dingtalk_rate_limits_retry_once_in_order(
    tmp_path,
    monkeypatch,
    mock_http,
    status,
    payload,
    persistent,
):
    waits, sends = [], []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(dingtalk.asyncio, "sleep", sleep)

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        body = json.loads(request.content)
        sends.append(json.loads(body["msgParam"])["text"])
        if len(sends) == 1 or persistent:
            return httpx.Response(status, json=payload, headers={"Retry-After": "120"})
        return httpx.Response(200, json={"processQueryKey": f"message-{len(sends)}"})

    mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    text = "字" * 3800 + "后续"
    try:
        message = _outbound(ChannelType.DINGTALK, "staff-1", text=text)
        if persistent:
            with pytest.raises(RuntimeError, match="频率受限"):
                await adapter.send(message)
        else:
            assert await adapter.send(message) == "message-2"
        assert sends == [text[:3800]] * 2 + ([] if persistent else ["后续"])
        assert waits == [3.0]
    finally:
        await adapter.stop()


async def test_dingtalk_group_markdown_respects_utf8_byte_limit(tmp_path, mock_http):
    chunks = []

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        param = json.loads(request.content)["msgParam"]
        assert len(param.encode("utf-8")) <= 15000
        chunk = json.loads(param)["text"]
        assert len(chunk) <= 3800
        chunks.append(chunk)
        return httpx.Response(200, json={"processQueryKey": f"chunk-{len(chunks)}"})

    mock_http(http)
    adapter = DingTalkAdapter(_settings(tmp_path))
    text = "🌊" * 3800
    try:
        await adapter.send(
            _outbound(ChannelType.DINGTALK, "cid-group", scope=ChatScope.GROUP, text=text)
        )
        assert "".join(chunks) == text and len(chunks) == 2
    finally:
        await adapter.stop()


@pytest.mark.parametrize("phase", ("upload", "download"))
async def test_dingtalk_proxy_only_blocks_the_oapi_and_signed_media_hosts(
    tmp_path,
    mock_http,
    caplog,
    phase,
):
    caplog.set_level(logging.DEBUG)
    settings = _settings(
        tmp_path,
        HTTPS_PROXY=_PROXY,
        PROXY_ENABLED=True,
        PROXY_ONLY=True,
        NO_PROXY="*,oapi.dingtalk.com,files.dingtalk.example",
    )
    manager = ProxyManager(settings)

    def http(request):
        if request.url.path.endswith("/accessToken"):
            if phase == "upload":
                manager.config.default_proxy = ""
            return _dt_token()
        if phase == "download" and request.url.path.endswith("/messageFiles/download"):
            manager.config.default_proxy = ""
            return httpx.Response(200, json={"downloadUrl": _SIGNED_MEDIA})
        pytest.fail("strict proxy policy permitted a media request")

    requests, clients = mock_http(http)
    adapter = DingTalkAdapter(settings, proxy_manager=manager)
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)
    try:
        if phase == "upload":
            image = _local_attachment(tmp_path, "图.png", _PNG, AttachmentKind.IMAGE)
            with pytest.raises(ProxyRequiredError, match="仅走代理"):
                await adapter.send(
                    _outbound(ChannelType.DINGTALK, "staff-1", text="", attachments=[image])
                )
            assert len(requests) == 1
        else:
            await adapter._handle_message(
                _dt_message(
                    msgtype="picture",
                    text={},
                    content={"downloadCode": "fixture"},
                )
            )
            message = await _next(inbound)
            assert "仅走代理" in message.text and not message.attachments
            assert len(requests) == 2
        assert [route for route, _ in clients] == [_PROXY]
        assert all(req.url.host == "api.dingtalk.com" for req in requests)
        assert "仅走代理" in adapter.status().extra["last_error"]
    finally:
        await adapter.stop()
    assert _SIGNED_MEDIA not in caplog.text and _DT_ACCESS not in caplog.text


async def _dc_event(socket, op, data=None, *, seq=None, name=None):
    await socket.send(json.dumps({"op": op, "d": data, "s": seq, "t": name}))


async def _dc_hello(socket, interval=60_000):
    await _dc_event(socket, 10, {"heartbeat_interval": interval})
    return await _receive(socket)


async def _dc_ready(socket, endpoint, *, seq=1):
    await _dc_event(
        socket,
        0,
        {
            "user": {"id": "100", "username": "muse-bot"},
            "session_id": "session-1",
            "resume_gateway_url": f"{endpoint}/resume",
        },
        seq=seq,
        name="READY",
    )


def _dc_message(**overrides):
    return {
        "id": "201",
        "channel_id": "301",
        "author": {"id": "401", "username": "alice", "global_name": "Alice"},
        "content": "hello DM",
        **overrides,
    }


async def test_discord_gateway_messages_and_passive_dm(tmp_path, mock_http, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(discord, "random", lambda: 0.0)
    async with _ws_server() as (endpoint, connections):

        def http(request):
            assert request.headers["authorization"] == f"Bot {_DC_TOKEN}"
            assert (
                request.headers["user-agent"]
                == "MuseConnect (https://github.com/znc15/MuseConnect, 0.5)"
            )
            if str(request.url) == f"{_DISCORD_API}/gateway/bot":
                assert request.method == "GET"
                return httpx.Response(200, json={"url": f"{endpoint}/gateway"})
            assert str(request.url) == f"{_DISCORD_API}/channels/301/messages"
            return httpx.Response(200, json={"id": "sent"})

        requests, clients = mock_http(http)
        adapter = DiscordAdapter(_settings(tmp_path))
        inbound = asyncio.Queue()
        release_dm = asyncio.Event()

        async def handle(message):
            inbound.put_nowait(message)
            if message.scope == ChatScope.PRIVATE:
                await release_dm.wait()

        adapter.set_inbound_handler(handle)
        async with _started(adapter):
            socket = await _next(connections)
            assert socket.request.path == "/gateway?v=10&encoding=json"
            identify = await _dc_hello(socket)
            assert identify["op"] == 2 and identify["d"]["token"] == _DC_TOKEN
            assert identify["d"]["intents"] == (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)
            assert identify["d"]["properties"]["browser"] == "MuseConnect"
            assert await _receive(socket) == {"op": 1, "d": None}
            await _dc_event(socket, 11)
            await _dc_ready(socket, endpoint)
            await _dc_event(socket, 0, _dc_message(), seq=2, name="MESSAGE_CREATE")
            dm = await _next(inbound)
            assert (dm.scope, dm.chat_id, dm.user_id, dm.user_name, dm.text) == (
                ChatScope.PRIVATE,
                "301",
                "401",
                "Alice",
                "hello DM",
            )
            assert dm.mentioned_bot and adapter.status().connected
            assert (adapter.bot_id, adapter.bot_username) == ("100", "muse-bot")
            await _dc_event(socket, 1)
            assert await _receive(socket) == {"op": 1, "d": 2}
            await _dc_event(socket, 11)

            for seq, author in ((3, {"id": "999", "bot": True}), (4, {"id": "100"})):
                await _dc_event(
                    socket, 0, _dc_message(author=author), seq=seq, name="MESSAGE_CREATE"
                )
            guild = _dc_message(
                guild_id="501",
                channel_id="302",
                id="202",
                content="<@!100>：  check this",
                mentions=[{"id": "100"}],
                referenced_message={
                    "id": "180",
                    "content": "old answer",
                    "author": {"id": "100", "username": "muse-bot"},
                },
            )
            await _dc_event(socket, 0, guild, seq=5, name="MESSAGE_CREATE")
            message = await _next(inbound)
            assert (message.scope, message.chat_id, message.message_id) == (
                ChatScope.GROUP,
                "302",
                "202",
            )
            assert message.text == "check this" and message.mentioned_bot
            assert (
                message.reply_to_message_id,
                message.reply_to_text,
                message.reply_to_sender,
            ) == (
                "180",
                "old answer",
                "muse-bot",
            )
            guild.update(id="203", content="reply without ping", mentions=[])
            await _dc_event(socket, 0, guild, seq=6, name="MESSAGE_CREATE")
            assert (await _next(inbound)).mentioned_bot
            guild.update(id="204", referenced_message=None, content="<@100> hello")
            await _dc_event(socket, 0, guild, seq=7, name="MESSAGE_CREATE")
            assert (await _next(inbound)).text == "hello"
            guild.update(id="205", content="ordinary guild message")
            await _dc_event(socket, 0, guild, seq=8, name="MESSAGE_CREATE")
            assert not (await _next(inbound)).mentioned_bot

            assert (
                await adapter.send(
                    _outbound(
                        ChannelType.DISCORD,
                        dm.chat_id,
                        reply_to_message_id=dm.message_id,
                    )
                )
                == "sent"
            )
            assert len(requests) == 2
            assert json.loads(requests[1].content)["message_reference"] == {"message_id": "201"}
            release_dm.set()
        assert socket.close_code == 1000
        assert not adapter.status().connected and all(client.is_closed for _, client in clients)
    # The server sees the IDENTIFY frame; the client must never log it at DEBUG.
    assert "unit-discord-bot-" not in caplog.text + adapter.status().model_dump_json()


async def test_discord_reconnect_resumes_then_identifies_after_invalid_session(tmp_path, mock_http):
    async with _ws_server() as (endpoint, connections):
        requests, _ = mock_http(lambda _: httpx.Response(200, json={"url": f"{endpoint}/new"}))
        adapter = DiscordAdapter(_settings(tmp_path))
        async with _started(adapter):
            first = await _next(connections)
            assert (await _dc_hello(first))["op"] == 2
            await _dc_ready(first, endpoint, seq=0)
            await _eventually(lambda: adapter.status().connected)
            await _dc_event(first, 7)

            second = await _next(connections)
            assert first.close_code == 4000
            assert second.request.path == "/resume?v=10&encoding=json"
            assert await _dc_hello(second) == {
                "op": 6,
                "d": {"token": _DC_TOKEN, "session_id": "session-1", "seq": 0},
            }
            await _dc_event(second, 0, {}, seq=5, name="RESUMED")
            await _eventually(lambda: adapter.status().connected)
            await _dc_event(second, 9, False)

            third = await _next(connections)
            assert second.close_code == 1000
            assert third.request.path == "/new?v=10&encoding=json"
            assert (await _dc_hello(third))["op"] == 2
            assert [str(req.url) for req in requests] == [f"{_DISCORD_API}/gateway/bot"] * 2


async def test_discord_periodic_heartbeat_closes_after_missing_ack(
    tmp_path, mock_http, monkeypatch
):
    monkeypatch.setattr(discord, "random", lambda: 0.0)
    async with _ws_server() as (endpoint, connections):
        mock_http(lambda _: httpx.Response(200, json={"url": endpoint}))
        adapter = DiscordAdapter(_settings(tmp_path))
        async with _started(adapter):
            socket = await _next(connections)
            assert (await _dc_hello(socket, interval=250))["op"] == 2
            assert await _receive(socket) == {"op": 1, "d": None}
            await _dc_event(socket, 11)
            await _dc_ready(socket, endpoint, seq=8)
            assert await _receive(socket) == {"op": 1, "d": 8}
            await asyncio.wait_for(socket.wait_closed(), _TIMEOUT)
            assert socket.close_code == 4000
            await _eventually(
                lambda: not adapter.status().connected and "心跳未确认" in adapter.status().detail
            )


async def test_discord_downloads_media_without_bot_auth_and_checks_actual_size(
    tmp_path, mock_http, caplog
):
    caplog.set_level(logging.DEBUG)

    class OversizeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            block = b"x" * (1024 * 1024)
            for _ in range(21):
                yield block

    def http(request):
        assert "authorization" not in request.headers
        assert request.method == "GET"
        if request.url.path == "/lying-size":
            return httpx.Response(200, stream=OversizeStream())
        return httpx.Response(200, content=request.url.path.encode())

    requests, clients = mock_http(http)
    settings = _settings(tmp_path, HTTPS_PROXY=_PROXY, PROXY_ENABLED=True)
    adapter = DiscordAdapter(settings)
    inbound = asyncio.Queue()
    adapter.set_inbound_handler(inbound.put)

    def file(path, filename, size):
        return {
            "filename": filename,
            "url": f"https://cdn.discordapp.com/{path}?ex=unit-cdn-secret",
            "size": size,
        }

    try:
        await adapter._handle_message(
            _dc_message(
                attachments=[
                    file("image", "..\\photo.png", 6),
                    file("audio", "clip.ogg", 6) | {"content_type": "audio/ogg"},
                    file("file", "doc.txt", 5),
                    file("too-large", "too-large.txt", 20 * 1024 * 1024 + 1),
                    file("lying-size", "lying.txt", 1),
                ]
            )
        )
        message = await _next(inbound)
        assert [req.url.path for req in requests] == ["/image", "/audio", "/file", "/lying-size"]
        assert [route for route, _ in clients] == [_PROXY]
        assert [(file.kind, file.filename) for file in message.attachments] == [
            (AttachmentKind.IMAGE, "photo.png"),
            (AttachmentKind.AUDIO, "clip.ogg"),
            (AttachmentKind.FILE, "doc.txt"),
        ]
        paths = [Path(file.local_path) for file in message.attachments]
        assert all(path.parent == settings.media_dir for path in paths)
        assert [path.read_bytes() for path in paths] == [b"/image", b"/audio", b"/file"]
        assert len(list(settings.media_dir.iterdir())) == 3
    finally:
        await adapter.stop()
    assert "unit-cdn-secret" not in caplog.text


async def test_discord_rest_chunking_proactive_dm_cache_and_multipart(tmp_path, mock_http):
    upload_attempts = 0

    def http(request):
        nonlocal upload_attempts
        if request.url.path.endswith("/users/@me/channels"):
            assert request.method == "POST"
            assert json.loads(request.content) == {"recipient_id": "person"}
            return httpx.Response(200, json={"id": "dm-channel", "type": 1})
        assert request.method == "POST" and request.url.path.endswith(
            "/channels/dm-channel/messages"
        )
        if request.headers["content-type"].startswith("multipart/form-data"):
            upload_attempts += 1
            if upload_attempts == 1:
                return httpx.Response(429, json={"retry_after": 0})
        return httpx.Response(200, json={"id": "sent"})

    requests, _ = mock_http(http)
    adapter = DiscordAdapter(_settings(tmp_path))
    path = tmp_path / "report.txt"
    path.write_bytes(b"report bytes")
    text = "x" * 4001
    try:
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DISCORD,
                    "person",
                    text=text,
                    reply_to_message_id="original",
                )
            )
            == "sent"
        )
        chunks = [json.loads(req.content) for req in requests[1:]]
        assert [len(chunk["content"]) for chunk in chunks] == [1950, 1950, 101]
        assert "".join(chunk["content"] for chunk in chunks) == text
        assert chunks[0]["message_reference"] == {"message_id": "original"}
        assert all("message_reference" not in chunk for chunk in chunks[1:])
        assert (
            await adapter.send(
                _outbound(
                    ChannelType.DISCORD,
                    "person",
                    text="report",
                    attachments=[Attachment(kind=AttachmentKind.FILE, local_path=str(path))],
                )
            )
            == "sent"
        )
        assert len(requests) == 6 and upload_attempts == 2
        upload = requests[-1]
        mime = f"Content-Type: {upload.headers['content-type']}\r\n\r\n".encode()
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in BytesParser(policy=policy.default)
            .parsebytes(mime + upload.content)
            .iter_parts()
        }
        payload = json.loads(parts["payload_json"].get_payload(decode=True))
        assert payload["content"] == "report"
        assert payload["attachments"] == [{"id": 0, "filename": "report.txt"}]
        file = parts["files[0]"]
        assert file.get_filename() == "report.txt" and file.get_content_type() == "text/plain"
        assert file.get_payload(decode=True) == b"report bytes"
    finally:
        await adapter.stop()


@pytest.mark.parametrize("channel_type", (1, 0))
async def test_discord_saved_dm_id_is_verified_before_sending(tmp_path, mock_http, channel_type):
    def http(request):
        if request.url.path.endswith("/users/@me/channels"):
            return httpx.Response(404, json={"code": 10013})
        if request.method == "GET":
            assert request.url.path.endswith("/channels/saved")
            return httpx.Response(200, json={"id": "saved", "type": channel_type})
        assert request.method == "POST" and request.url.path.endswith("/channels/saved/messages")
        return httpx.Response(200, json={"id": "sent"})

    requests, _ = mock_http(http)
    adapter = DiscordAdapter(_settings(tmp_path))
    message = _outbound(ChannelType.DISCORD, "saved")
    try:
        if channel_type == 1:
            assert await adapter.send(message) == "sent"
            assert await adapter.send(message) == "sent"
            assert [req.method for req in requests] == ["POST", "GET", "POST", "POST"]
        else:
            with pytest.raises(RuntimeError, match="私聊目标"):
                await adapter.send(message)
            assert [req.method for req in requests] == ["POST", "GET"]
    finally:
        await adapter.stop()


async def test_discord_typing_reaction_progress_edit_and_delete(tmp_path, mock_http):
    def http(request):
        if request.url.path.endswith("/typing") or "/reactions/" in request.url.path:
            status = 403 if "denied" in request.url.path else 204
            return httpx.Response(status)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": "progress"})

    requests, _ = mock_http(http)
    adapter = DiscordAdapter(_settings(tmp_path))
    try:
        await adapter.send_typing("channel")
        assert await adapter.set_reaction("channel", "message", "👀")
        await adapter.send_typing("denied")
        assert not await adapter.set_reaction("denied", "message", "👀")
        assert (
            await adapter.send_progress("channel", "working...", reply_to_message_id="message")
            == "progress"
        )
        assert await adapter.edit_progress("channel", "progress", "new progress")
        assert not await adapter.edit_progress("channel", "progress", "x" * 1951)
        assert await adapter.delete_message("channel", "progress")
        assert [(req.method, req.url.raw_path.decode()) for req in requests] == [
            ("POST", "/api/v10/channels/channel/typing"),
            ("PUT", f"/api/v10/channels/channel/messages/message/reactions/{quote('👀')}/@me"),
            ("POST", "/api/v10/channels/denied/typing"),
            ("PUT", f"/api/v10/channels/denied/messages/message/reactions/{quote('👀')}/@me"),
            ("POST", "/api/v10/channels/channel/messages"),
            ("PATCH", "/api/v10/channels/channel/messages/progress"),
            ("DELETE", "/api/v10/channels/channel/messages/progress"),
        ]
        assert json.loads(requests[4].content)["message_reference"] == {"message_id": "message"}
        assert json.loads(requests[5].content)["content"] == "new progress"
    finally:
        await adapter.stop()


@pytest.mark.parametrize("adapter_type", (DingTalkAdapter, DiscordAdapter))
async def test_proxy_only_blocks_adapter_rest_and_status_is_chinese(
    tmp_path, mock_http, adapter_type
):
    def no_io(_request):
        pytest.fail("Proxy-only policy let an external HTTP request through")

    requests, clients = mock_http(no_io)
    settings = _settings(tmp_path, PROXY_ONLY=True, PROXY_ENABLED=True, NO_PROXY="*")
    adapter = adapter_type(settings)
    async with _started(adapter):
        await _eventually(lambda: "已拦截" in adapter.status().detail)
        with pytest.raises(ProxyRequiredError, match="仅走代理"):
            await adapter.send(_outbound(adapter.channel_type, "target", scope=ChatScope.GROUP))
        assert not adapter.status().connected
        assert not requests and not clients


@pytest.mark.parametrize("adapter_type", (DingTalkAdapter, DiscordAdapter))
@pytest.mark.parametrize("block_gateway", (False, True))
async def test_websocket_uses_resolved_proxy_or_blocks_before_open(
    tmp_path,
    mock_http,
    monkeypatch,
    adapter_type,
    block_gateway,
):
    settings = _settings(tmp_path, HTTPS_PROXY=_PROXY, PROXY_ENABLED=True, PROXY_ONLY=True)
    manager = ProxyManager(settings)
    endpoint = "wss://gateway.example/connect"

    def http(_request):
        if block_gateway:
            manager.config.default_proxy = ""
        return httpx.Response(200, json={"endpoint": endpoint, "url": endpoint, "ticket": "t"})

    requests, clients = mock_http(http)
    calls = []

    def connect(url, **kwargs):
        calls.append((url, kwargs))
        raise OSError(f"error containing credentials: {_PROXY}")

    module = dingtalk if adapter_type is DingTalkAdapter else discord
    monkeypatch.setattr(module.websockets, "connect", connect)
    adapter = adapter_type(settings, proxy_manager=manager)
    async with _started(adapter):
        await _eventually(lambda: adapter.status().extra["last_error"] is not None)
        assert [route for route, _ in clients] == [_PROXY] and len(requests) == 1
        if block_gateway:
            assert not calls and "已拦截" in adapter.status().detail
        else:
            ((url, kwargs),) = calls
            assert url.startswith(endpoint + "?")
            assert kwargs["proxy"] == _PROXY
            assert "unit-proxy-secret" not in adapter.status().model_dump_json()


@pytest.mark.parametrize("adapter_type", (DingTalkAdapter, DiscordAdapter))
async def test_reload_proxy_reconnects_and_replaces_http_client(tmp_path, mock_http, adapter_type):
    async with _ws_server() as (endpoint, connections):

        def http(request):
            if request.url.path.endswith(("/connections/open", "/gateway/bot")):
                return httpx.Response(
                    200, json={"endpoint": endpoint, "url": endpoint, "ticket": "t"}
                )
            if request.url.path.endswith("/accessToken"):
                return httpx.Response(200, json={"accessToken": "access", "expireIn": 3600})
            return httpx.Response(200, json={"id": "sent", "processQueryKey": "sent"})

        _, clients = mock_http(http)
        settings = _settings(tmp_path)
        manager = ProxyManager(settings)
        adapter = adapter_type(settings, proxy_manager=manager)
        async with _started(adapter):
            first = await _next(connections)
            if adapter_type is DiscordAdapter:
                assert (await _dc_hello(first))["op"] == 2
                await _dc_ready(first, endpoint)
            await _eventually(lambda: adapter.status().connected)
            assert clients[0][0] is None and not clients[0][1].is_closed
            manager.config.enabled = True
            manager.config.default_proxy = _PROXY
            await adapter.reload_proxy(manager.config)
            await asyncio.wait_for(first.wait_closed(), _TIMEOUT)
            assert clients[0][1].is_closed
            second = await _next(connections)
            if adapter_type is DiscordAdapter:
                assert second.request.path.startswith("/resume?")
                assert (await _dc_hello(second))["op"] == 6
                await _dc_event(second, 0, {}, seq=2, name="RESUMED")
            await _eventually(lambda: adapter.status().connected)
            assert (
                await adapter.send(
                    _outbound(
                        adapter.channel_type,
                        "group",
                        scope=ChatScope.GROUP,
                    )
                )
                == "sent"
            )
            assert [route for route, _ in clients] == [None, _PROXY]
        assert all(client.is_closed for _, client in clients) and not adapter.status().connected
