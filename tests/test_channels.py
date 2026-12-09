from __future__ import annotations

import asyncio
import base64
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosedOK

from muse_connect.channels import onebot_v11, telegram
from muse_connect.channels.onebot_v11 import OneBotV11Adapter
from muse_connect.channels.telegram import TelegramAdapter
from muse_connect.config import Settings
from muse_connect.models import (
    ApprovalChoice,
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    OutboundMessage,
)


def _settings(tmp_path: Path, **values) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "MUSE_CONNECT_DATA_DIR": tmp_path,
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "MUSE_PROXY": "",
            "ONEBOT_ENABLED": True,
            "ONEBOT_MODE": "reverse",
            "ONEBOT_ACCESS_TOKEN": "",
            "TELEGRAM_ENABLED": True,
            "TELEGRAM_BOT_TOKEN": "12345:unit-test-token",
            "TELEGRAM_SYNC_COMMANDS": False,
            **values,
        },
    )


def _mock_http(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("proxy", None)
        kwargs.setdefault("trust_env", False)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    factory = Mock(side_effect=client)
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return factory


class _Socket:
    def __init__(self, *, headers=None, query=None, peer="127.0.0.1"):
        self.headers = httpx.Headers(headers or {})
        self.query_params = query or {}
        self.client = SimpleNamespace(host=peer)
        self.accepted = asyncio.Event()
        self.closed: list[int] = []
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def accept(self):
        self.accepted.set()

    async def close(self, code, reason=None):
        self.closed.append(code)
        self.incoming.put_nowait(WebSocketDisconnect(code))

    async def receive_text(self):
        frame = await self.incoming.get()
        if isinstance(frame, Exception):
            raise frame
        return frame

    async def recv(self):
        return await self.receive_text()

    async def send_json(self, frame):
        self.outgoing.put_nowait(frame)

    async def send(self, frame):
        self.outgoing.put_nowait(json.loads(frame))

    def feed(self, frame):
        self.incoming.put_nowait(json.dumps(frame))

    def echo(self, request, data=None, *, status="ok", retcode=0, wording=""):
        self.feed(
            {
                "echo": request["echo"],
                "data": data,
                "status": status,
                "retcode": retcode,
                "wording": wording,
            }
        )

    async def request(self):
        return await asyncio.wait_for(self.outgoing.get(), 2)


@asynccontextmanager
async def _reverse(adapter, socket=None):
    socket = socket or _Socket()
    task = asyncio.create_task(adapter.handle_reverse_ws(socket))
    try:
        await asyncio.wait_for(socket.accepted.wait(), 2)
        yield socket
    finally:
        await adapter.stop()
        await asyncio.wait_for(task, 2)


def _qq_inbound(message, *, group=False, message_id=7):
    return {
        "post_type": "message",
        "message_type": "group" if group else "private",
        "self_id": 99,
        "user_id": 21,
        "group_id": 22,
        "message_id": message_id,
        "sender": {"nickname": "Sky", "card": "Sky in QQ" if group else ""},
        "message": message,
    }


def _qq_outbound(chat_id="21", scope=ChatScope.PRIVATE, **kwargs):
    return OutboundMessage(channel=ChannelType.QQ, chat_id=chat_id, scope=scope, **kwargs)


@pytest.mark.parametrize(
    ("headers", "query", "allowed"),
    [
        ({"Authorization": "Bearer relay-token", "X-Client-Role": "Universal"}, {}, True),
        ({}, {"access_token": "relay-token"}, True),
        ({"Authorization": "Basic relay-token"}, {}, False),
        ({"Authorization": "Bearer invalid"}, {"access_token": "错误"}, False),
        ({}, {}, False),
    ],
)
async def test_onebot_reverse_auth(tmp_path, headers, query, allowed):
    adapter = OneBotV11Adapter(_settings(tmp_path, ONEBOT_ACCESS_TOKEN="relay-token"))
    socket = _Socket(headers={**headers, "X-Self-ID": "99"}, query=query)
    if allowed:
        async with _reverse(adapter, socket):
            status = adapter.status()
            assert status.enabled and status.connected and status.channel == ChannelType.QQ
            assert status.extra["mode"] == "reverse" and status.extra["self_id"] == "99"
        assert socket.closed == [1001]
    else:
        await adapter.handle_reverse_ws(socket)
        assert not socket.accepted.is_set()
        assert socket.closed == [1008]
    assert not adapter.status().connected


async def test_onebot_reverse_disabled_and_second_peer(tmp_path):
    disabled = OneBotV11Adapter(_settings(tmp_path, ONEBOT_ENABLED=False))
    rejected = _Socket()
    await disabled.handle_reverse_ws(rejected)
    assert rejected.closed == [1008]
    assert not disabled.status().enabled

    adapter = OneBotV11Adapter(_settings(tmp_path))
    async with _reverse(adapter):
        second_peer = _Socket()
        await adapter.handle_reverse_ws(second_peer)
        assert second_peer.closed == [1013] and adapter.status().connected


async def test_onebot_reverse_requires_events_and_actions_on_one_socket(tmp_path):
    adapter = OneBotV11Adapter(_settings(tmp_path))
    event_only = _Socket(headers={"X-Client-Role": "Event"})
    await adapter.handle_reverse_ws(event_only)
    assert event_only.closed == [1008] and not adapter.status().connected


async def test_onebot_cq_and_array_messages_download_and_resolve_media(tmp_path, monkeypatch):
    downloads = []

    async def respond(request):
        downloads.append(str(request.url))
        if request.url.path == "/image.png":
            return httpx.Response(
                200, content=b"downloaded image", headers={"content-type": "image/png"}
            )
        if request.url.path == "/voice.silk":
            return httpx.Response(200, content=b"downloaded silk")
        assert request.url.path == "/report.pdf"
        return httpx.Response(200, content=b"downloaded report")

    _mock_http(monkeypatch, respond)
    settings = _settings(tmp_path)
    adapter = OneBotV11Adapter(settings)
    messages = asyncio.Queue()
    adapter.set_inbound_handler(messages.put)
    recording = tmp_path / "cache file.amr"
    recording.write_bytes(b"shared voice")
    image_b64 = base64.b64encode(b"embedded image").decode()

    async with _reverse(adapter) as socket:
        socket.feed({"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 99})
        socket.feed(
            _qq_inbound(
                "你好&#91;QQ&#93;&amp; [CQ:at,qq=99]请看看"
                "[CQ:image,url=https://cdn.example/image.png]"
                "[CQ:record,url=https://cdn.example/voice.silk?one=a&#44;b&amp;two=x=y]"
                "[CQ:file,name=../report.pdf,url=https://cdn.example/report.pdf]",
                group=True,
            )
        )
        cq = await asyncio.wait_for(messages.get(), 2)
        assert (cq.chat_id, cq.user_id, cq.user_name, cq.message_id) == (
            "22",
            "21",
            "Sky in QQ",
            "7",
        )
        assert cq.scope == ChatScope.GROUP and cq.text == "你好[QQ]& 请看看"
        assert cq.mentioned_bot and cq.is_voice_input
        assert [a.kind for a in cq.attachments] == [
            AttachmentKind.IMAGE,
            AttachmentKind.VOICE,
            AttachmentKind.FILE,
        ]
        assert [a.filename for a in cq.attachments] == ["image.png", "voice.silk", "report.pdf"]
        assert [Path(a.local_path).read_bytes() for a in cq.attachments] == [
            b"downloaded image",
            b"downloaded silk",
            b"downloaded report",
        ]
        assert all(Path(a.local_path).parent == settings.media_dir for a in cq.attachments)
        assert adapter.status().extra["last_heartbeat"] is not None

        socket.feed(
            _qq_inbound(
                [
                    {"type": "at", "data": {"qq": "all"}},
                    {"type": "at", "data": {"qq": 100}},
                    {"type": "text", "data": {"text": "  array voice "}},
                    {
                        "type": "image",
                        "data": {"name": "image.png", "file": f"base64://{image_b64}"},
                    },
                    {"type": "record", "data": {"file": recording.as_uri()}},
                ],
                message_id=8,
            )
        )
        array = await asyncio.wait_for(messages.get(), 2)
        assert array.chat_id == "21" and array.scope == ChatScope.PRIVATE
        assert array.text == "array voice" and not array.mentioned_bot and array.is_voice_input
        assert [a.kind for a in array.attachments] == [AttachmentKind.IMAGE, AttachmentKind.VOICE]
        assert [Path(a.local_path).read_bytes() for a in array.attachments] == [
            b"embedded image",
            b"shared voice",
        ]
        assert Path(array.attachments[1].local_path) != recording
        assert Path(array.attachments[1].local_path).suffix == ".amr"
        socket.feed(
            _qq_inbound(
                [
                    {"type": "at", "data": {"qq": 99}},
                    {"type": "text", "data": {"text": "array mention"}},
                ],
                group=True,
            )
        )
        assert (await asyncio.wait_for(messages.get(), 2)).mentioned_bot

    assert downloads == [
        "https://cdn.example/image.png",
        "https://cdn.example/voice.silk?one=a,b&two=x=y",
        "https://cdn.example/report.pdf",
    ]


async def test_onebot_remote_tokenless_peer_does_not_read_local_files(tmp_path):
    settings = _settings(tmp_path)
    adapter = OneBotV11Adapter(settings)
    messages = asyncio.Queue()
    adapter.set_inbound_handler(messages.put)
    private_file = tmp_path / "private.txt"
    private_file.write_text("private data", encoding="utf-8")
    async with _reverse(adapter, _Socket(peer="192.0.2.10")) as socket:
        socket.feed(
            _qq_inbound(
                [
                    {"type": "file", "data": {"url": private_file.as_uri()}},
                    {"type": "text", "data": {"text": "keep this message"}},
                ]
            )
        )
        message = await asyncio.wait_for(messages.get(), 2)
        assert message.text == "keep this message" and message.attachments == []
    assert not settings.media_dir.exists()


async def test_onebot_correlates_private_and_group_echoes_out_of_order(tmp_path):
    adapter = OneBotV11Adapter(_settings(tmp_path))
    async with _reverse(adapter) as socket:
        private = asyncio.create_task(adapter.send(_qq_outbound(text="private reply")))
        group = asyncio.create_task(
            adapter.send(
                _qq_outbound(
                    "22",
                    ChatScope.GROUP,
                    text="group reply",
                    reply_to_message_id="7",
                )
            )
        )
        frames = {
            frame["action"]: frame for frame in [await socket.request(), await socket.request()]
        }
        assert frames["send_private_msg"]["params"] == {
            "user_id": 21,
            "message": [{"type": "text", "data": {"text": "private reply"}}],
        }
        assert frames["send_group_msg"]["params"] == {
            "group_id": 22,
            "message": [
                {"type": "reply", "data": {"id": "7"}},
                {"type": "text", "data": {"text": "group reply"}},
            ],
        }
        socket.feed({"echo": "other-client", "status": "ok", "data": {"message_id": 100}})
        socket.echo(frames["send_group_msg"], {"message_id": 202})
        assert await asyncio.wait_for(group, 2) == "202"
        assert not private.done()
        socket.echo(frames["send_private_msg"], {"message_id": 101})
        assert await asyncio.wait_for(private, 2) == "101"
        assert not adapter._pending


async def test_onebot_reads_echoes_while_processing_inbound_voice(tmp_path):
    adapter = OneBotV11Adapter(_settings(tmp_path))
    received = asyncio.Queue()

    async def reply(message):
        result = await adapter.send(_qq_outbound(message.chat_id, text="Heard you"))
        await received.put((message, result))

    adapter.set_inbound_handler(reply)
    async with _reverse(adapter) as socket:
        socket.feed(
            _qq_inbound("[CQ:record,file=opaque-record-id][CQ:file,file_id=opaque-file-id]")
        )
        download = await socket.request()
        assert download["action"] == "get_record"
        assert download["params"] == {"file": "opaque-record-id", "out_format": "mp3"}
        socket.echo(
            download, {"file_name": "voice.mp3", "base64": base64.b64encode(b"voice").decode()}
        )
        download = await socket.request()
        assert download["action"] == "get_file"
        assert download["params"] == {"file_id": "opaque-file-id"}
        socket.echo(
            download, {"file_name": "notes.txt", "base64": base64.b64encode(b"notes").decode()}
        )
        send = await socket.request()
        assert send["action"] == "send_private_msg"
        socket.echo(send, {"message_id": 303})
        message, sent_id = await asyncio.wait_for(received.get(), 2)
        assert sent_id == "303" and message.is_voice_input
        assert message.attachments[0].source_ref == "opaque-record-id"
        assert Path(message.attachments[0].local_path).read_bytes() == b"voice"
        assert message.attachments[1].kind == AttachmentKind.FILE
        assert Path(message.attachments[1].local_path).read_bytes() == b"notes"


async def test_onebot_offline_file_notice_and_dedupe_and_url_fallbacks(tmp_path, monkeypatch):
    downloads = []

    async def respond(request):
        downloads.append(str(request.url))
        if request.url.path == "/offline.pdf":
            return httpx.Response(
                200, content=b"%PDF-offline", headers={"content-type": "application/pdf"}
            )
        if request.url.path == "/private.docx":
            return httpx.Response(200, content=b"private-docx-body")
        if request.url.path == "/group.zip":
            return httpx.Response(200, content=b"PK-group-zip")
        if request.url.path == "/clip.mp4":
            return httpx.Response(
                200, content=b"mp4-bytes", headers={"content-type": "video/mp4"}
            )
        return httpx.Response(404)

    _mock_http(monkeypatch, respond)
    adapter = OneBotV11Adapter(_settings(tmp_path, ONEBOT_ACCESS_TOKEN="tok"))
    messages = asyncio.Queue()
    adapter.set_inbound_handler(messages.put)

    # Use a remote peer so allow_local=False (simulating separate LLBot & MuseConnect containers).
    remote = _Socket(
        headers={"Authorization": "Bearer tok", "X-Self-ID": "99"},
        peer="172.18.0.5",
    )
    async with _reverse(adapter, remote) as socket:
        # 1) Private offline_file notice + duplicate companion [CQ:file] message.
        socket.feed(
            {
                "post_type": "notice",
                "notice_type": "offline_file",
                "self_id": 99,
                "user_id": 21,
                "file": {
                    "name": "offline.pdf",
                    "size": 12,
                    "url": "https://cdn.example/offline.pdf",
                },
            }
        )
        notice_msg = await asyncio.wait_for(messages.get(), 2)
        assert notice_msg.scope == ChatScope.PRIVATE and notice_msg.chat_id == "21"
        assert len(notice_msg.attachments) == 1
        assert notice_msg.attachments[0].kind == AttachmentKind.FILE
        assert notice_msg.attachments[0].filename == "offline.pdf"
        assert Path(notice_msg.attachments[0].local_path).read_bytes() == b"%PDF-offline"

        # Companion message for the exact same private file should be deduplicated.
        socket.feed(
            _qq_inbound(
                [
                    {
                        "type": "file",
                        "data": {
                            "name": "offline.pdf",
                            "url": "https://cdn.example/offline.pdf",
                        },
                    }
                ],
                message_id=90,
            )
        )
        await asyncio.sleep(0.05)
        assert messages.empty()

        # 2) Private file where get_file returns unreadable container path -> falls back to get_private_file_url.
        socket.feed(
            _qq_inbound(
                [{"type": "file", "data": {"file_id": "priv-f1", "name": "private.docx"}}],
                message_id=91,
            )
        )
        req1 = await socket.request()
        assert req1["action"] == "get_file" and req1["params"] == {"file_id": "priv-f1"}
        socket.echo(req1, {"file": "/other-container/private.docx"})
        req2 = await socket.request()
        assert req2["action"] == "get_private_file_url" and req2["params"] == {"file_id": "priv-f1"}
        socket.echo(req2, {"url": "https://cdn.example/private.docx"})
        priv_msg = await asyncio.wait_for(messages.get(), 2)
        assert len(priv_msg.attachments) == 1
        assert priv_msg.attachments[0].filename == "private.docx"
        assert Path(priv_msg.attachments[0].local_path).read_bytes() == b"private-docx-body"

        # 3) Group file where get_file fails -> falls back to get_group_file_url, plus video segment.
        socket.feed(
            _qq_inbound(
                [
                    {"type": "at", "data": {"qq": 99}},
                    {"type": "file", "data": {"file_id": "/grp-f2", "busid": 102, "name": "group.zip"}},
                    {"type": "video", "data": {"url": "https://cdn.example/clip.mp4"}},
                ],
                group=True,
                message_id=92,
            )
        )
        g_req1 = await socket.request()
        assert g_req1["action"] == "get_file"
        socket.echo(g_req1, None, status="failed", retcode=100, wording="unsupported")
        g_req2 = await socket.request()
        assert g_req2["action"] == "get_group_file_url"
        assert g_req2["params"] == {"group_id": 22, "file_id": "/grp-f2", "busid": 102}
        socket.echo(g_req2, {"url": "https://cdn.example/group.zip"})
        grp_msg = await asyncio.wait_for(messages.get(), 2)
        assert grp_msg.scope == ChatScope.GROUP and grp_msg.mentioned_bot
        assert [a.kind for a in grp_msg.attachments] == [AttachmentKind.FILE, AttachmentKind.VIDEO]
        assert Path(grp_msg.attachments[0].local_path).read_bytes() == b"PK-group-zip"
        assert Path(grp_msg.attachments[1].local_path).read_bytes() == b"mp4-bytes"


@pytest.mark.parametrize(
    ("scope", "target", "key"),
    [
        (ChatScope.PRIVATE, "private", "user_id"),
        (ChatScope.GROUP, "group", "group_id"),
    ],
)
async def test_onebot_sends_media_and_uploads_files(tmp_path, scope, target, key):
    adapter = OneBotV11Adapter(_settings(tmp_path))
    image = tmp_path / "image.png"
    voice = tmp_path / "voice.mp3"
    file = tmp_path / "report.pdf"
    for path in (image, voice, file):
        path.write_bytes(path.stem.encode())
    voice_b64 = base64.b64encode(voice.read_bytes()).decode()
    image_b64 = base64.b64encode(image.read_bytes()).decode()
    attachments = [
        Attachment(kind=AttachmentKind.IMAGE, local_path=str(image)),
        Attachment(kind=AttachmentKind.IMAGE, url="https://cdn.example/drawing.png"),
        Attachment(kind=AttachmentKind.VOICE, local_path=str(voice)),
        Attachment(kind=AttachmentKind.AUDIO, data_b64=voice_b64),
        Attachment(kind=AttachmentKind.FILE, local_path=str(file), filename=file.name),
        Attachment(
            kind=AttachmentKind.FILE, filename="remote.pdf", url="https://cdn.example/remote.pdf"
        ),
    ]
    async with _reverse(adapter) as socket:
        task = asyncio.create_task(
            adapter.send(_qq_outbound("21", scope, text="Here", attachments=attachments))
        )
        request = await socket.request()
        assert request["action"] == f"send_{target}_msg" and request["params"][key] == 21
        assert request["params"]["message"] == [
            {"type": "text", "data": {"text": "Here"}},
            {"type": "image", "data": {"file": f"base64://{image_b64}"}},
            {"type": "image", "data": {"file": "https://cdn.example/drawing.png"}},
            {"type": "record", "data": {"file": f"base64://{voice_b64}"}},
            {"type": "record", "data": {"file": f"base64://{voice_b64}"}},
            {
                "type": "text",
                "data": {"text": "\n文件：remote.pdf\nhttps://cdn.example/remote.pdf"},
            },
        ]
        socket.echo(request, {"message_id": 505})
        upload = await socket.request()
        assert upload["action"] == f"upload_{target}_file"
        assert upload["params"] == {key: 21, "file": str(file.resolve()), "name": "report.pdf"}
        socket.echo(upload)
        assert await asyncio.wait_for(task, 2) == "505"


async def test_onebot_delete_timeout_error_and_disconnect_cleanup(tmp_path, monkeypatch):
    adapter = OneBotV11Adapter(_settings(tmp_path))
    async with _reverse(adapter) as socket:
        delete = asyncio.create_task(adapter.delete_message("21", "17"))
        request = await socket.request()
        assert request["action"] == "delete_msg" and request["params"] == {"message_id": 17}
        socket.echo(request)
        assert await asyncio.wait_for(delete, 2)

        failed = asyncio.create_task(adapter.send(_qq_outbound(text="bad request")))
        socket.echo(await socket.request(), status="failed", retcode=100)
        with pytest.raises(RuntimeError, match=r"send_private_msg failed \(retcode 100\)"):
            await asyncio.wait_for(failed, 2)

        with monkeypatch.context() as patch:
            patch.setattr(onebot_v11, "_ACTION_TIMEOUT", 0.01)
            with pytest.raises(TimeoutError, match="send_private_msg timed out"):
                await adapter.send(_qq_outbound(text="wait for echo"))
        assert not adapter._pending
        socket.echo(
            await socket.request(), {"message_id": 100}
        )  # Late reply to the timed-out action.

        pending = asyncio.create_task(adapter.send(_qq_outbound(text="will disconnect")))
        await socket.request()
        await socket.close(1000)
        with pytest.raises(
            ConnectionError, match="disconnected while waiting for send_private_msg"
        ):
            await asyncio.wait_for(pending, 2)
        assert not adapter._pending and not adapter.status().connected


async def test_onebot_file_upload_transfers_bytes_if_napcat_cannot_access_path(tmp_path):
    adapter = OneBotV11Adapter(_settings(tmp_path))
    path = tmp_path / "report.pdf"
    path.write_bytes(b"document")
    async with _reverse(adapter) as socket:
        task = asyncio.create_task(
            adapter.send(
                _qq_outbound(
                    attachments=[
                        Attachment(kind=AttachmentKind.FILE, local_path=str(path)),
                    ]
                )
            )
        )
        upload = await socket.request()
        assert upload["action"] == "upload_private_file"
        assert upload["params"] == {
            "user_id": 21,
            "file": str(path.resolve()),
            "name": "report.pdf",
        }
        socket.echo(upload, status="failed", retcode=1200, wording=f"识别URL失败, uri= {path}")
        retry = await socket.request()
        assert retry["action"] == "upload_private_file" and retry["echo"] != upload["echo"]
        assert retry["params"] == {
            "user_id": 21,
            "file": "base64://ZG9jdW1lbnQ=",
            "name": "report.pdf",
        }
        socket.echo(retry)
        assert await asyncio.wait_for(task, 2) is None


async def test_onebot_forward_connects_reconnects_and_stops(tmp_path, monkeypatch):
    first, second = _Socket(), _Socket()
    opened = asyncio.Queue()
    closed = []
    sockets = iter((first, second))

    @asynccontextmanager
    async def connecting(url, *, additional_headers, host, proxy=None):
        assert url == "ws://relay.example:3001"
        assert host == "relay.example" and proxy is None
        assert additional_headers == {"Authorization": "Bearer forward-token"}
        socket = next(sockets)
        opened.put_nowait(socket)
        try:
            yield socket
        finally:
            closed.append(socket)

    monkeypatch.setattr(onebot_v11.websockets, "connect", connecting)
    adapter = OneBotV11Adapter(
        _settings(
            tmp_path,
            ONEBOT_MODE="forward",
            ONEBOT_FORWARD_WS_URL="ws://relay.example:3001",
            ONEBOT_ACCESS_TOKEN="forward-token",
        )
    )
    await adapter.start()
    try:
        assert await asyncio.wait_for(opened.get(), 2) is first
        assert adapter.status().connected
        first.incoming.put_nowait(ConnectionClosedOK(None, None))
        assert await asyncio.wait_for(opened.get(), 3) is second
        assert adapter.status().connected and adapter.status().extra["mode"] == "forward"
        packet = asyncio.create_task(adapter.send(_qq_outbound(text="forward reply")))
        request = await second.request()
        assert request["action"] == "send_private_msg"
        second.echo(request, {"message_id": 77})
        assert await asyncio.wait_for(packet, 2) == "77"
    finally:
        await adapter.stop()
    assert not adapter.status().connected and closed == [first, second]


def _tg_ok(result):
    return httpx.Response(200, json={"ok": True, "result": result})


def _tg_message(update_id, *, group=False, **fields):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id + 100,
            "chat": {"id": -21 if group else 42, "type": "supergroup" if group else "private"},
            "from": {"id": 42, "first_name": "Sky", "last_name": "Blue"},
            **fields,
        },
    }


async def test_telegram_polls_with_proxy_and_normalizes_messages_and_attachments(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="httpx")
    polls = []
    file_ids = []
    files = {
        "large": ("photos/large.jpg", b"large photo", "image/jpeg"),
        "voice": ("voice/file 1.oga", b"ogg voice", "application/octet-stream"),
        "document": ("documents/file.pdf", b"report", "application/pdf"),
        "audio": ("music/song.mp3", b"audio", "audio/mpeg"),
    }
    updates = [
        _tg_message(10, text="Hello from Telegram"),
        _tg_message(
            11,
            group=True,
            caption="@MuseBridgeBot, draw this",
            photo=[
                {"file_id": "small", "width": 16, "height": 10, "file_size": 100},
                {"file_id": "large", "width": 64, "height": 30, "file_size": 50},
            ],
        ),
        _tg_message(
            12,
            group=True,
            reply_to_message={"from": {"id": 90}},
            voice={"file_id": "voice", "duration": 3},
        ),
        _tg_message(
            13,
            document={"file_id": "document", "file_name": "../report.pdf"},
            audio={"file_id": "audio", "file_name": "song.mp3", "duration": 5},
        ),
        _tg_message(14, group=True, text="@MuseBridgeBot2 and mail@MuseBridgeBot.example"),
        _tg_message(15, group=True, text="/help@musebridgebot now"),
    ]
    second_poll = asyncio.Event()
    cancelled = asyncio.Event()
    settings = _settings(tmp_path, MUSE_PROXY="http://proxy.example:1234")
    token = settings.telegram_bot_token

    async def respond(request):
        assert request.url.host == "api.telegram.org"
        if request.method == "GET":
            assert request.url.path.startswith(f"/file/bot{token}/")
            for path, data, mime in files.values():
                if request.url.path == f"/file/bot{token}/{path}":
                    return httpx.Response(200, content=data, headers={"content-type": mime})
            pytest.fail(f"Unexpected test download: {request.url.path}")
        api_path = request.url.path
        assert api_path.startswith(f"/bot{token}/")
        method = api_path.rsplit("/", 1)[1]
        body = json.loads(await request.aread())
        if method == "getMe":
            return _tg_ok({"id": 90, "username": "MuseBridgeBot"})
        if method == "getFile":
            file_id = body["file_id"]
            file_ids.append(file_id)
            return _tg_ok({"file_path": files[file_id][0]})
        assert method == "getUpdates"
        polls.append(body)
        if len(polls) == 1:
            return _tg_ok(updates)
        second_poll.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    factory = _mock_http(monkeypatch, respond)
    adapter = TelegramAdapter(settings)
    received = asyncio.Queue()
    adapter.set_inbound_handler(received.put)
    await adapter.start()
    try:
        await asyncio.wait_for(second_poll.wait(), 2)
        messages = {
            m.message_id: m for m in [await asyncio.wait_for(received.get(), 2) for _ in updates]
        }
        allowed_updates = ["message", "callback_query", "message_reaction"]
        assert polls == [
            {"offset": offset, "timeout": 30, "allowed_updates": allowed_updates}
            for offset in (0, 16)
        ]
        direct = messages["110"]
        assert (direct.chat_id, direct.user_id, direct.user_name) == ("42", "42", "Sky Blue")
        assert direct.text == "Hello from Telegram" and direct.scope == ChatScope.PRIVATE
        assert direct.channel == ChannelType.TELEGRAM and not direct.mentioned_bot
        group = messages["111"]
        assert group.chat_id == "-21" and group.scope == ChatScope.GROUP
        assert group.text == "draw this" and group.mentioned_bot
        assert (
            group.attachments[0].source_ref == "large"
            and group.attachments[0].kind == AttachmentKind.IMAGE
        )
        assert Path(group.attachments[0].local_path).read_bytes() == b"large photo"
        record = messages["112"]
        assert record.mentioned_bot and record.is_voice_input and record.text == ""
        assert (
            record.attachments[0].kind == AttachmentKind.VOICE
            and record.attachments[0].duration_sec == 3
        )
        assert record.attachments[0].filename == "file 1.ogg"
        assert Path(record.attachments[0].local_path).suffix == ".ogg"
        assert Path(record.attachments[0].local_path).read_bytes() == b"ogg voice"
        document, music = messages["113"].attachments
        assert (document.kind, document.filename, document.size_bytes) == (
            AttachmentKind.FILE,
            "report.pdf",
            6,
        )
        assert (music.kind, music.filename, music.duration_sec) == (
            AttachmentKind.AUDIO,
            "song.mp3",
            5,
        )
        assert not messages["113"].is_voice_input
        assert (
            not messages["114"].mentioned_bot
            and messages["114"].text == updates[4]["message"]["text"]
        )
        assert messages["115"].mentioned_bot and messages["115"].text == "/help now"
        assert sorted(file_ids) == sorted(files)
        assert all(
            Path(a.local_path).parent == settings.media_dir
            for m in messages.values()
            for a in m.attachments
        )
        status = adapter.status()
        assert (
            status.enabled and status.connected and status.extra["bot_username"] == "MuseBridgeBot"
        )
        assert status.extra["last_error"] is None and status.extra["bot_id"] == 90
    finally:
        await adapter.stop()
    assert cancelled.is_set() and not adapter.status().connected
    assert factory.call_args_list and all(
        call.kwargs == {
            "proxy": settings.effective_proxy,
            "timeout": 45.0,
            "trust_env": False,
            "follow_redirects": False,
        }
        for call in factory.call_args_list
    )
    assert token not in caplog.text
    assert "/file/bot<redacted>/" in caplog.text and "/bot<redacted>/getMe" in caplog.text


async def test_telegram_typing_progress_edit_delete_and_approval_keyboard(tmp_path, monkeypatch):
    calls = []

    async def respond(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append((method, json.loads(await request.aread())))
        return _tg_ok(True if method in ("deleteMessage", "sendChatAction") else {"message_id": 61})

    _mock_http(monkeypatch, respond)
    adapter = TelegramAdapter(_settings(tmp_path))
    await adapter.send_typing("-21", ChatScope.GROUP)
    assert (
        await adapter.send_progress(
            "-21", "Working", scope=ChatScope.GROUP, reply_to_message_id="8"
        )
        == "61"
    )
    assert await adapter.edit_progress("-21", "61", "Almost ready", scope=ChatScope.GROUP)
    assert await adapter.delete_message("-21", "61")
    assert (
        await adapter.send_approval(
            "42",
            ApprovalRequest(
                approval_id="ap-1",
                title="Send the email?",
                description="Draft is ready.",
                choices=[
                    ApprovalChoice(id="allow_once", label="Allow once"),
                    ApprovalChoice(id="deny", label="Don't send"),
                ],
            ),
        )
        == "61"
    )
    assert (
        await adapter.send_approval("42", ApprovalRequest(approval_id="ap-2", title="Send file?"))
        == "61"
    )
    long_id = "长" * 20
    assert (
        await adapter.send_approval(
            "42", ApprovalRequest(approval_id=long_id, title="Send report?")
        )
        == "61"
    )

    assert calls[:4] == [
        ("sendChatAction", {"chat_id": -21, "action": "typing"}),
        (
            "sendMessage",
            {
                "chat_id": -21,
                "text": "Working",
                "parse_mode": "HTML",
                "reply_parameters": {
                    "message_id": 8,
                    "allow_sending_without_reply": True,
                },
            },
        ),
        ("editMessageText", {"chat_id": -21, "message_id": 61, "text": "Almost ready", "parse_mode": "HTML"}),
        ("deleteMessage", {"chat_id": -21, "message_id": 61}),
    ]
    assert calls[4] == (
        "sendMessage",
        {
            "chat_id": 42,
            "text": "<b>Send the email?</b>\n\nDraft is ready.",
            "parse_mode": "HTML",
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "Allow once", "callback_data": "approve:ap-1:allow_once"},
                        {"text": "Don't send", "callback_data": "approve:ap-1:deny"},
                    ]
                ]
            },
        },
    )
    assert calls[5][1]["reply_markup"]["inline_keyboard"][0] == [
        {"text": "Approve", "callback_data": "approve:ap-2:approve"},
        {"text": "Deny", "callback_data": "approve:ap-2:deny"},
    ]
    assert "reply_markup" not in calls[6][1] and f"/approve {long_id} yes" in calls[6][1]["text"]


@pytest.mark.parametrize("callback_acknowledged", [True, False])
async def test_telegram_callback_turns_into_command_while_another_turn_is_running(
    tmp_path,
    monkeypatch,
    callback_acknowledged,
):
    offsets = []
    answers = []
    first_turn = asyncio.Event()
    cancelled = asyncio.Event()
    callbacks = asyncio.Queue()
    callback_update = {
        "update_id": 31,
        "callback_query": {
            "id": "query-31",
            "from": {"id": 42, "first_name": "Sky"},
            "message": {"message_id": 101, "chat": {"id": -21, "type": "supergroup"}},
            "data": "approve:req-321:allow_once:tool@7",
        },
    }

    async def route(inbound):
        if inbound.text == "Long turn":
            first_turn.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        else:
            await callbacks.put(inbound)

    async def respond(request):
        method = request.url.path.rsplit("/", 1)[1]
        if method == "getMe":
            return _tg_ok({"id": 90, "username": "MuseBridgeBot"})
        body = json.loads(await request.aread())
        if method == "answerCallbackQuery":
            answers.append(body)
            if callback_acknowledged:
                return _tg_ok(True)
            return httpx.Response(400, json={"ok": False, "description": "Query is too old"})
        assert method == "getUpdates"
        offsets.append(body["offset"])
        if len(offsets) == 1:
            return _tg_ok([_tg_message(30, text="Long turn")])
        if len(offsets) == 2:
            await first_turn.wait()
            return _tg_ok([callback_update])
        await asyncio.Future()

    _mock_http(monkeypatch, respond)
    adapter = TelegramAdapter(_settings(tmp_path))
    adapter.set_inbound_handler(route)
    await adapter.start()
    try:
        callback = await asyncio.wait_for(callbacks.get(), 2)
        assert not cancelled.is_set()
        assert callback.text == "/approve req-321 allow_once:tool@7"
        assert (callback.chat_id, callback.user_id, callback.message_id) == ("-21", "42", "101")
        assert callback.scope == ChatScope.GROUP and callback.mentioned_bot
        assert answers == [{"callback_query_id": "query-31"}]
        assert offsets == [0, 31, 32]
    finally:
        await adapter.stop()
    assert cancelled.is_set()


async def test_telegram_sends_native_ogg_mp3_fallback_photo_and_document(tmp_path, monkeypatch):
    calls = []

    async def respond(request):
        calls.append(
            (
                request.url.path.rsplit("/", 1)[1],
                request.headers["content-type"],
                await request.aread(),
            )
        )
        return _tg_ok({"message_id": len(calls)})

    _mock_http(monkeypatch, respond)
    adapter = TelegramAdapter(_settings(tmp_path))
    ogg = tmp_path / "voice.ogg"
    mp3 = tmp_path / "fallback.mp3"
    pdf = tmp_path / "file.pdf"
    for path in (ogg, mp3, pdf):
        path.write_bytes(f"sample {path.name}".encode())

    message_id = await adapter.send(
        OutboundMessage(
            channel=ChannelType.TELEGRAM,
            chat_id="42",
            text="Here are the files",
            reply_to_message_id="12",
            attachments=[
                Attachment(kind=AttachmentKind.IMAGE, url="https://cdn.example/image.png"),
                Attachment(kind=AttachmentKind.VOICE, local_path=str(ogg)),
                Attachment(kind=AttachmentKind.VOICE, local_path=str(mp3), mime_type="audio/ogg"),
                Attachment(kind=AttachmentKind.FILE, local_path=str(pdf)),
            ],
        )
    )
    assert message_id == "1"
    calls = [call for call in calls if call[0] != "sendChatAction"]
    assert [method for method, _, _ in calls] == [
        "sendMessage",
        "sendPhoto",
        "sendVoice",
        "sendAudio",
        "sendDocument",
    ]
    assert json.loads(calls[0][2])["text"] == "Here are the files"
    assert json.loads(calls[1][2])["photo"] == "https://cdn.example/image.png"
    for (_, content_type, body), path, field in zip(
        calls[2:], (ogg, mp3, pdf), ("voice", "audio", "document"), strict=True
    ):
        assert content_type.startswith("multipart/form-data")
        assert f'name="{field}"; filename="{path.name}"'.encode() in body
        assert path.read_bytes() in body
        assert b'"message_id": 12' in body
    assert b"Content-Type: audio/mpeg" in calls[3][2]


async def test_telegram_poll_errors_back_off_respect_retry_after_and_recover(tmp_path, monkeypatch):
    polls = 0
    identity_attempts = 0
    sleeps = []
    recovered = asyncio.Event()
    real_sleep = asyncio.sleep
    adapter = TelegramAdapter(_settings(tmp_path))

    async def sleep(delay):
        status = adapter.status()
        assert not status.connected and status.extra["last_error"]
        sleeps.append(delay)
        await real_sleep(0)

    async def respond(request):
        nonlocal polls, identity_attempts
        if request.url.path.endswith("/getMe"):
            identity_attempts += 1
            if identity_attempts == 1:
                return httpx.Response(
                    503, json={"ok": False, "description": "Identity unavailable"}
                )
            return _tg_ok({"id": 90, "username": "MuseBridgeBot"})
        polls += 1
        if polls < 3:
            return httpx.Response(503, json={"ok": False, "description": "Unavailable"})
        if polls == 3:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 9}})
        if polls == 4:
            return _tg_ok([])
        recovered.set()
        await asyncio.Future()

    monkeypatch.setattr(telegram.asyncio, "sleep", sleep)
    _mock_http(monkeypatch, respond)
    await adapter.start()
    try:
        assert adapter.status().extra["last_error"] == "Telegram getMe: Identity unavailable"
        await asyncio.wait_for(recovered.wait(), 2)
        assert identity_attempts == 2 and sleeps == [1.0, 1.0, 2.0, 9]
        assert adapter.status().connected and adapter.status().extra["last_error"] is None
    finally:
        await adapter.stop()


@pytest.mark.parametrize("enabled", [True, False])
async def test_telegram_missing_token_or_disabled_does_not_poll(tmp_path, monkeypatch, enabled):
    factory = Mock()
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    adapter = TelegramAdapter(_settings(tmp_path, TELEGRAM_ENABLED=enabled, TELEGRAM_BOT_TOKEN=""))
    await adapter.start()
    status = adapter.status()
    assert status.enabled == enabled and not status.connected
    if enabled:
        assert "token" in status.extra["last_error"]
    factory.assert_not_called()
    await adapter.stop()
