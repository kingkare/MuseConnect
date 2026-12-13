"""Acceptance tests for the offline simulator and the 0.3.25 upstream protocol."""

from __future__ import annotations

import asyncio
import base64
import os
import stat
import struct
import time
import zlib
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from muse_cli import gateway as sdk
from noise.connection import Keypair, NoiseConnection

from muse_connect.config import Settings
from muse_connect.models import Attachment, AttachmentKind, PollEventsResult
from muse_connect.muse import gateway as gateway_module
from muse_connect.muse import media as media_module
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.muse.gateway import (
    MuseGateway,
    _install_chunked_sender,
    parse_cookie_input,
)
from muse_connect.muse.media import (
    extract_attachments_from_event,
    prepare_outbound_items,
    sniff_image_mime,
)
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.muse.watcher import MuseWatcher
from muse_connect.store import StateStore

AT_MS = 1_767_225_600_123


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        MUSE_COOKIE="",
        MUSE_PROXY="",
        HTTP_PROXY="",
        HTTPS_PROXY="",
        MUSE_REPLY_TIMEOUT_SEC=2,
        MUSE_REPLY_QUIET_SEC=0,
        MUSE_MEDIA_QUIET_SEC=0,
    )


@pytest.fixture
async def store(settings):
    store = StateStore(settings.db_path)
    await store.initialize()
    try:
        yield store
    finally:
        await store.close()


def chat_event(seq, role="assistant", text="", *, status="completed", **fields):
    mid = f"msg-{seq}"
    return {
        "event_name": f"message.{role}",
        "seq": seq,
        "message_id": mid,
        "occurred_at_ms": AT_MS,
        "payload": {
            "message_id": mid,
            "role": role,
            "display_text": text,
            "status": status,
            **fields,
        },
    }


class Wire:
    """Blocking SDK double; the gateway still uses the installed parsers/routes."""

    vm_id = "vm-unit-test"

    def __init__(self):
        self.histories = {}
        self.responses = {"identity": {"name": "Muse Tester"}, "sessions.list": {"sessions": []}}
        self.call_json = Mock(side_effect=self.respond)
        self._open = Mock(return_value=7)
        self.download_file = Mock(side_effect=lambda ref: ref.encode())
        self.close = Mock()

    def respond(self, method, *, body=None, **_kwargs):
        if method == "chat.history":
            events = self.histories.get(body.get("session_id"), [])
            events = [e for e in events if e["seq"] < body.get("before_seq", 10**9)]
            return {
                "chat_events": events[-body["limit"] :],
                "has_more": len(events) > body["limit"],
            }
        return self.responses[method]


@pytest.fixture
def wire(settings, monkeypatch):
    settings.cookies_file.parent.mkdir(parents=True)
    settings.cookies_file.write_text("hatch_sess=old-session\n", encoding="utf-8")
    wire = Wire()
    monkeypatch.setattr(sdk, "Gateway", Mock(return_value=wire))
    return wire


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  bare-token_7  ", {"hatch_sess": "bare-token_7"}),
        ("YWJjZA==", {"hatch_sess": "YWJjZA=="}),
        ("Cookie: datr=a==; hatch_sess=valid; z=", {"datr": "a==", "hatch_sess": "valid", "z": ""}),
        ('{"cookies": {"hatch_sess": "abc", "datr": "d"}}', {"hatch_sess": "abc", "datr": "d"}),
        ('{"hatch_sess": "direct"}', {"hatch_sess": "direct"}),
        (
            "\ufeff# Netscape HTTP Cookie File\n"
            "other.test\tFALSE\t/\tTRUE\t0\thatch_sess\tignored\n"
            ".muse.ai\tTRUE\t/\tTRUE\t0\tdatr\tabc=\n"
            "#HttpOnly_muse.ai\tFALSE\t/\tTRUE\t0\thatch_sess\tfrom-jar\n",
            {"datr": "abc=", "hatch_sess": "from-jar"},
        ),
    ],
)
def test_cookie_formats(raw, expected):
    assert parse_cookie_input(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "hatch_sess=",
        'hatch_sess=""; datr=secret-marker',
        "datr=secret-marker",
        '{"cookies":{"datr":"secret-marker"}}',
        '{"hatch_sess":null}',
        '{"hatch_sess":false}',
        '{"hatch_sess":"secret-marker"',
        '[{"hatch_sess":"secret-marker"}]',
        "hatch_sess=secret-marker\r\nInjected: value; datr=yes",
        "# Netscape HTTP Cookie File\nother.test\tFALSE\t/\tTRUE\t0\thatch_sess\tsecret-marker",
    ],
)
def test_cookie_errors_do_not_include_supplied_values(raw):
    with pytest.raises(MuseAuthError) as caught:
        parse_cookie_input(raw)
    assert "secret-marker" not in str(caught.value)


async def test_gateway_startup_without_cookie_is_recoverable(settings, monkeypatch):
    factory = Mock()
    monkeypatch.setattr(sdk, "Gateway", factory)
    gateway = MuseGateway(settings)
    status = await gateway.connect()
    assert not status.connected and not status.authenticated and not status.cookie_present
    assert status.last_error and status.last_checked_at
    factory.assert_not_called()
    with pytest.raises(MuseAuthError):
        await gateway.list_sessions()


async def test_gateway_initial_cookie_uses_temp_and_proxy(settings, monkeypatch):
    settings = settings.model_copy(
        update={"muse_cookie": "initial-session", "muse_proxy": "socks5://127.0.0.1:9999"}
    )
    wire = Wire()
    real_loader = sdk.load_cookies
    paths = []

    def load(path):
        paths.append(Path(path))
        assert Path(path).parent == settings.cookies_file.parent
        assert Path(path) != settings.cookies_file and not settings.cookies_file.exists()
        return real_loader(path)

    def open_gateway(cookie_header, vm_id=None):
        assert cookie_header == "hatch_sess=initial-session"
        assert all(
            os.environ[name] == settings.effective_proxy
            for name in ("HTTP_PROXY", "https_proxy", "wss_proxy")
        )
        return wire

    monkeypatch.setenv("HTTPS_PROXY", "http://previous-proxy.test:8000")
    monkeypatch.setattr(sdk, "load_cookies", load)
    monkeypatch.setattr(sdk, "Gateway", open_gateway)
    gateway = MuseGateway(settings)
    status = await gateway.connect()
    assert status.connected and status.authenticated and status.cookie_present
    assert status.vm_id == wire.vm_id and status.identity == "Muse Tester"
    assert real_loader(settings.cookies_file) == "hatch_sess=initial-session"
    assert paths and not paths[0].exists()
    if os.name == "posix":
        assert stat.S_IMODE(settings.cookies_file.stat().st_mode) == 0o600
    assert os.environ["HTTPS_PROXY"] == "http://previous-proxy.test:8000"
    await gateway.close()
    wire.close.assert_called_once()


@pytest.mark.parametrize(
    ("upstream_error", "auth_error"),
    [
        (sdk.AuthError("auth/check -> 401 echo-secret"), True),
        (sdk.AuthError("api/session -> 503 echo-secret"), False),
    ],
)
async def test_gateway_does_not_save_unvalidated_startup_cookie(
    settings, monkeypatch, upstream_error, auth_error
):
    settings = settings.model_copy(update={"muse_cookie": "echo-secret"})
    monkeypatch.setattr(sdk, "Gateway", Mock(side_effect=upstream_error))
    gateway = MuseGateway(settings)
    status = await gateway.connect()
    assert not status.authenticated and status.last_error and "echo-secret" not in status.last_error
    assert not settings.cookies_file.exists()
    assert list(settings.muse_config_dir.iterdir()) == []
    with pytest.raises(MuseAuthError if auth_error else MuseGatewayError):
        await gateway.list_pending_approvals()


async def test_gateway_cookie_update_does_not_replace_working_session_before_auth(
    settings, wire, monkeypatch, caplog
):
    new_wire = Wire()
    persisted = settings.cookies_file.read_bytes()
    gateway = MuseGateway(settings)
    await gateway.connect()

    def try_cookie(cookies, vm_id=None):
        assert settings.cookies_file.read_bytes() == persisted
        assert len(list(settings.muse_config_dir.glob(".cookies-*"))) == 1
        if cookies == "hatch_sess=bad-secret":
            raise sdk.AuthError("auth/check -> 401 bad-secret")
        assert cookies == "hatch_sess=fresh-session"
        return new_wire

    monkeypatch.setattr(sdk, "Gateway", try_cookie)
    with pytest.raises(MuseAuthError) as caught:
        await gateway.update_cookie("bad-secret")
    assert "bad-secret" not in str(caught.value) + caplog.text
    assert settings.cookies_file.read_bytes() == persisted
    assert (await gateway.get_status()).authenticated
    assert list(settings.muse_config_dir.iterdir()) == [settings.cookies_file]
    wire.close.assert_not_called()

    assert (await gateway.update_cookie("fresh-session")).authenticated
    assert sdk.load_cookies(settings.cookies_file) == "hatch_sess=fresh-session"
    assert list(settings.muse_config_dir.iterdir()) == [settings.cookies_file]
    wire.close.assert_called_once()


async def test_gateway_rpc_auth_failure_clears_connection_then_allows_relogin(
    settings, wire, monkeypatch
):
    gateway = MuseGateway(settings)
    assert (await gateway.connect()).authenticated
    wire.call_json.side_effect = sdk.GatewayError(401, {"error": "do-not-disclose-cookie"})
    with pytest.raises(MuseAuthError) as caught:
        await gateway.poll_main_events(0)
    assert "do-not-disclose-cookie" not in str(caught.value)
    assert not (await gateway.get_status()).authenticated
    wire.close.assert_called_once()

    recovered = Wire()
    monkeypatch.setattr(sdk, "Gateway", Mock(return_value=recovered))
    assert (await gateway.update_cookie("fresh-login")).authenticated
    assert (await gateway.list_sessions())[0].is_main


async def test_real_session_and_history_contract(settings, wire):
    gateway = MuseGateway(settings)
    wire.responses.update(
        {
            "sessions.list": {
                "sessions": [
                    {
                        "session_id": "side",
                        "title": "调研",
                        "is_thread": True,
                        "updated_at_ms": AT_MS,
                    },
                    {
                        "session_id": "vm-main-real-id",
                        "title": "主对话",
                        "is_primary": True,
                        "pinned": True,
                    },
                    {"session_id": "archived", "is_thread": True, "archived": True},
                ]
            },
            "session.start": {"session_id": "new-side"},
            "session.rename": {},
        }
    )
    wire.histories[None] = [
        chat_event(4, "user", "今天有什么安排？"),
        chat_event(7, text="正在整理日程", status=None),
        {"event_name": "other.event", "seq": 8},
    ]
    wire.histories["side"] = [chat_event(8, text="调研结论")]
    sessions = await gateway.list_sessions()
    assert [(s.session_id, s.title, s.is_main, s.pinned) for s in sessions] == [
        (None, "主对话", True, True),
        ("side", "调研", False, False),
    ]
    assert [(s.session_id, s.archived) for s in await gateway.list_console_sessions()] == [
        (None, False), ("side", False), ("archived", True),
    ]
    assert (await gateway.create_session("新对话")).model_dump()["session_id"] == "new-side"
    assert (
        call(
            "session.start",
            body={
                "method": "/api/session/start",
                "params": {"origin": "fresh", "lifecycle": "persistent"},
            },
        )
        in wire.call_json.call_args_list
    )
    assert (
        call("session.rename", body={"session_id": "new-side", "title": "新对话"})
        in wire.call_json.call_args_list
    )

    messages = await gateway.get_history(limit=2)
    assert [(m.seq, m.role, m.session_id, m.is_commentary) for m in messages] == [
        (4, "user", None, False),
        (7, "assistant", None, True),
    ]
    assert messages[0].message_id == "msg-4"
    assert messages[0].created_at == datetime.fromtimestamp(AT_MS / 1000, tz=UTC)
    assert (await gateway.get_history("side", 3))[0].text == "调研结论"
    assert (
        call("chat.history", body={"limit": 2, "before_seq": 7}, timeout=None)
        in wire.call_json.call_args_list
    )
    assert (
        call("chat.history", body={"limit": 3, "session_id": "side"}, timeout=None)
        in wire.call_json.call_args_list
    )


async def test_console_session_operations_use_the_sdk_routes(settings, wire):
    gateway = MuseGateway(settings)
    wire.responses["session.rename"] = {}
    await gateway.update_session("side", "rename", "新名称")
    wire.call_json.assert_called_with(
        "session.rename", body={"session_id": "side", "title": "新名称"}
    )
    for action in ("pin", "unpin", "archive", "unarchive"):
        wire.responses[f"session.{action}"] = {"ok": True}
        await gateway.update_session("side", action)
        wire.call_json.assert_called_with(
            f"session.{action}", body={"method": f"/api/session/{action}", "session_id": "side"}
        )
    wire.responses["session.pin"] = {"ok": False}
    with pytest.raises(MuseGatewayError, match="拒绝"):
        await gateway.update_session("side", "pin")
    wire.call_json.reset_mock()
    with pytest.raises(MuseGatewayError, match="无效"):
        await gateway.update_session("side", "delete")
    wire.call_json.assert_not_called()


async def test_history_cursor_skips_non_messages_and_excludes_the_boundary(settings, wire):
    gateway = MuseGateway(settings)
    wire.histories["side"] = [
        chat_event(11, "user", "第一条"),
        chat_event(17, text="第二条"),
        {"event_name": "other.event", "seq": 21},
        chat_event(31, text="下一页起点"),
    ]
    history = await gateway.get_history_before("side", 2, before_seq=31)
    assert [(m.session_id, m.seq) for m in history] == [("side", 11), ("side", 17)]
    assert [
        entry for entry in wire.call_json.call_args_list if entry.args[0] == "chat.history"
    ] == [
        call(
            "chat.history", body={"session_id": "side", "limit": 2, "before_seq": 31}, timeout=None
        ),
        call(
            "chat.history", body={"session_id": "side", "limit": 2, "before_seq": 17}, timeout=None
        ),
    ]
    assert await gateway.get_history_before("side", 2, before_seq=11) == []


async def test_search_maps_primary_chat_id_to_the_history_scope(settings, wire):
    gateway = MuseGateway(settings)
    wire.responses["chat.search"] = {
        "hits": [
            {
                "session": {"session_id": "vm-primary", "is_primary": True},
                "chat_event": chat_event(14, text="主对话"),
            },
            {
                "session": {"session_id": "side", "is_thread": True},
                "chat_event": chat_event(9, text="侧边对话"),
            },
        ]
    }
    hits = await gateway.search_messages("对话")
    assert [(hit.session_id, hit.seq) for hit in hits] == [(None, 14), ("side", 9)]


async def test_media_extraction_canonicalizes_resources_and_sanitizes_names(settings):
    wire = Wire()
    event = chat_event(
        1,
        text="[数据](sandbox://workspace/reports/summary.csv)",
        data={
            "images": [
                {"path": "sandbox://workspace/a/CON.png", "mime": "image/png"},
                {
                    "variants": {
                        "original": "https://vm.metaaivm.com/media/raw/workspace/a/CON.png?x=1"
                    }
                },
                {"variants": {"original": "https://vm.metaaivm.com/media/raw/workspace/b/CON.png"}},
                {"path": "sandbox://workspace/无扩展名", "mime_type": "image/png"},
                {"path": "sandbox://workspace/absent.png", "missing": True},
                {"path": "sandbox://../rejected.png"},
                {"variants": []},
                None,
            ],
        },
        metadata={
            "attachments": [
                {
                    "path": "/workspace/user/file.txt",
                    "filename": "..\\..\\note?.txt",
                    "mime_type": "text/plain",
                },
            ]
        },
    )
    attachments = await extract_attachments_from_event(wire, event, settings.media_dir)
    assert [file.kind for file in attachments] == [
        AttachmentKind.IMAGE,
        AttachmentKind.IMAGE,
        AttachmentKind.IMAGE,
        AttachmentKind.FILE,
        AttachmentKind.FILE,
    ]
    assert len({file.filename for file in attachments}) == 5
    assert Path(attachments[2].filename).suffix == ".png"
    for attachment in attachments:
        assert attachment.url == f"/api/media/{attachment.filename}"
        assert Path(attachment.local_path).parent == settings.media_dir
        assert (
            Path(attachment.local_path).read_bytes()
            == sdk.media_path(attachment.source_ref).encode()
        )
        assert attachment.size_bytes == Path(attachment.local_path).stat().st_size
    assert wire.download_file.call_count == 5


async def test_outbound_file_context_uses_native_ref_and_safe_fallback():
    items = await prepare_outbound_items(
        Wire(),
        "帮我看看",
        [
            Attachment(
                kind="image",
                filename="本地.png",
                mime_type="image/png",
                local_path="secret-path",
                data_b64="secret-base64",
            ),
            Attachment(
                kind="file",
                filename="已有.csv",
                mime_type="text/csv",
                source_ref="sandbox://workspace/existing.csv",
            ),
            Attachment(
                kind="file",
                filename="坏路径.txt",
                mime_type="text/plain",
                source_ref="sandbox://../etc/passwd",
            ),
        ],
    )
    assert len(items) == 2
    assert items[0]["type"] == "text"
    assert "本地.png" in items[0]["text"] and "未传输文件内容" in items[0]["text"]
    assert "坏路径.txt" in items[0]["text"] and "未传输文件内容" in items[0]["text"]
    assert "secret-" not in items[0]["text"]
    assert items[1] == {
        "type": "file_ref",
        "mime_type": "text/csv",
        "path": "workspace/existing.csv",
        "filename": "已有.csv",
    }


async def test_prepare_outbound_items_sends_inline_image_and_file(tmp_path):
    # Reproduces issue #1: OneBot JPEG image saved with a .png filename.
    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x11\x22" * 512
    image_path = tmp_path / "FEDA9CEEE3B5230107E2F4927A37DA64.png"
    image_path.write_bytes(jpeg_bytes)

    pdf_bytes = b"%PDF-1.7\nhello muse\n"
    pdf_path = tmp_path / "report.pdf"
    pdf_path.write_bytes(pdf_bytes)

    assert sniff_image_mime(jpeg_bytes) == "image/jpeg"
    assert sniff_image_mime(b"\x89PNG\r\n\x1a\nxxxx") == "image/png"

    items = await prepare_outbound_items(
        Wire(),
        "帮我看图和文档",
        [
            Attachment(
                kind=AttachmentKind.IMAGE,
                filename="FEDA9CEEE3B5230107E2F4927A37DA64.png",
                mime_type="application/octet-stream",
                local_path=str(image_path),
                size_bytes=len(jpeg_bytes),
            ),
            Attachment(
                kind=AttachmentKind.FILE,
                filename="report.pdf",
                mime_type="application/pdf",
                local_path=str(pdf_path),
                size_bytes=len(pdf_bytes),
            ),
        ],
    )
    assert items == [
        {"type": "text", "text": "帮我看图和文档"},
        {
            "type": "image",
            "mime_type": "image/jpeg",
            "data_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
            "filename": "FEDA9CEEE3B5230107E2F4927A37DA64.png",
        },
        {
            "type": "file",
            "mime_type": "application/pdf",
            "data_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "filename": "report.pdf",
        },
    ]

    # Image-only turn (no caption) omits empty text item.
    image_only = await prepare_outbound_items(
        Wire(),
        "",
        [
            Attachment(
                kind=AttachmentKind.IMAGE,
                filename="only.jpg",
                mime_type="image/jpeg",
                data_b64=base64.b64encode(jpeg_bytes).decode("ascii"),
            )
        ],
    )
    assert len(image_only) == 1 and image_only[0]["type"] == "image"
    assert image_only[0]["mime_type"] == "image/jpeg"


async def test_prepare_outbound_items_uploads_large_and_overflow_files_via_fs_write(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(media_module, "_FILE_REF_THRESHOLD_BYTES", 100)
    monkeypatch.setattr(media_module, "_INLINE_CHAT_BUDGET_BYTES", 120)
    monkeypatch.setattr(media_module, "_FS_UPLOAD_CHUNK_BYTES", 40)

    large_pdf = tmp_path / "big report.pdf"
    pdf_data = b"%PDF" + bytes(range(101))
    large_pdf.write_bytes(pdf_data)

    img1 = tmp_path / "one.png"
    img1_data = b"\x89PNG\r\n\x1a\n" + b"a" * 70
    img1.write_bytes(img1_data)

    img2 = tmp_path / "two.png"
    img2_data = b"\x89PNG\r\n\x1a\n" + b"b" * 70
    img2.write_bytes(img2_data)

    calls: list[tuple[str, dict]] = []
    wire = Wire()
    wire.call_json.side_effect = lambda method, *, body=None, timeout=None: (
        calls.append((method, body)) or {"ok": True}
    )

    items = await prepare_outbound_items(
        wire,
        "分析一下",
        [
            Attachment(
                kind=AttachmentKind.FILE,
                filename="big report.pdf",
                mime_type="application/pdf",
                local_path=str(large_pdf),
                size_bytes=len(pdf_data),
            ),
            Attachment(
                kind=AttachmentKind.IMAGE,
                filename="one.png",
                mime_type="image/png",
                local_path=str(img1),
                size_bytes=len(img1_data),
            ),
            Attachment(
                kind=AttachmentKind.IMAGE,
                filename="two.png",
                mime_type="image/png",
                local_path=str(img2),
                size_bytes=len(img2_data),
            ),
        ],
    )
    assert items[0] == {"type": "text", "text": "分析一下"}
    # Large PDF uploaded in 3 chunks (40 + 40 + 25) to staging .part then renamed.
    assert items[1]["type"] == "file_ref"
    assert items[1]["mime_type"] == "application/pdf"
    assert items[1]["path"].startswith("workspace/user/files/big_report_0_")
    assert items[1]["path"].endswith(".pdf")
    # First image fits in inline budget (78 <= 120); second overflows (156 > 120) -> file_ref.
    assert items[2]["type"] == "image" and items[2]["filename"] == "one.png"
    assert items[3]["type"] == "file_ref" and items[3]["filename"] == "two.png"

    pdf_writes = [body for method, body in calls[:3] if method == "fs.write"]
    assert len(pdf_writes) == 3
    staging_path = pdf_writes[0]["path"]
    assert staging_path.startswith("workspace/user/files/.upload-")
    assert staging_path.endswith(".part")
    assert [w["overwrite"] for w in pdf_writes] == [True, False, False]
    assert [w["append"] for w in pdf_writes] == [False, True, True]
    assert [w["create_parent"] for w in pdf_writes] == [True, False, False]
    assert b"".join(base64.b64decode(w["data_base64"]) for w in pdf_writes) == pdf_data
    assert calls[3] == (
        "fs.rename",
        {
            "source": staging_path,
            "destination": items[1]["path"],
            "create_parent": True,
            "overwrite": True,
        },
    )


async def test_prepare_outbound_items_cleans_staging_on_failed_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(media_module, "_FILE_REF_THRESHOLD_BYTES", 20)
    monkeypatch.setattr(media_module, "_FS_UPLOAD_CHUNK_BYTES", 15)
    file_path = tmp_path / "broken.bin"
    file_path.write_bytes(b"x" * 35)

    calls: list[tuple[str, dict]] = []
    wire = Wire()

    def fail_second(method, *, body=None, timeout=None):
        calls.append((method, body))
        if method == "fs.write" and body.get("append"):
            raise sdk.GatewayError(500, "disk full")
        return {"ok": True}

    wire.call_json.side_effect = fail_second
    with pytest.raises(sdk.GatewayError):
        await prepare_outbound_items(
            wire,
            "",
            [Attachment(kind=AttachmentKind.FILE, filename="broken.bin", local_path=str(file_path))],
        )
    assert calls[-1][0] == "fs.delete"
    assert calls[-1][1]["path"] == calls[0][1]["path"]


def test_chunked_noise_sender_roundtrips_310kb_payload_and_rejects_oversized():
    initiator = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
    responder = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
    initiator.set_as_initiator()
    responder.set_as_responder()
    initiator.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
    responder.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
    initiator.start_handshake()
    responder.start_handshake()
    responder.read_message(initiator.write_message(b""))
    initiator.read_message(responder.write_message(b""))
    responder.read_message(initiator.write_message(b""))

    sent_frames: list[bytes] = []
    fake_gw = SimpleNamespace(
        noise=initiator,
        ws=SimpleNamespace(send_bytes=sent_frames.append),
        _send_lock=Lock(),
    )
    _install_chunked_sender(fake_gw)

    # Exact issue #1 scale (~310 KiB image -> ~414 KiB base64 inside ServiceFrame).
    big_frame = b"A" * 420_000
    fake_gw._send_envelope(0, big_frame)

    assert len(sent_frames) == 7
    chunk_ids = set()
    reassembled: dict[int, bytes] = {}
    for expected_index, encrypted in enumerate(sent_frames):
        assert len(encrypted) <= 65535
        plain = bytes(responder.decrypt(encrypted))
        nf = sdk.NoiseTransportFrame()
        nf.ParseFromString(plain)
        chunk_ids.add(nf.chunk_id)
        assert nf.chunk_index == expected_index
        assert nf.total_chunks == len(sent_frames)
        reassembled[nf.chunk_index] = bytes(nf.payload)

    assert len(chunk_ids) == 1
    outer = sdk.ServiceRequest()
    outer.ParseFromString(b"".join(reassembled[i] for i in range(len(sent_frames))))
    assert outer.service == 0
    assert outer.payload == big_frame

    with pytest.raises(MuseGatewayError, match="传输上限"):
        fake_gw._send_envelope(0, b"Z" * (0x1000000 + 1024))


async def test_gateway_send_message_handles_image_only_turn_and_tracks_reply(
    settings, wire, monkeypatch, tmp_path
):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.01)
    monkeypatch.setenv("MUSE_NODE_ID", "unit-node")
    gateway = MuseGateway(settings)

    img_bytes = b"\xff\xd8\xff\xe0" + b"\x42" * 128
    img_path = tmp_path / "photo.png"
    img_path.write_bytes(img_bytes)

    old = chat_event(10, text="旧消息")
    user_upload = {
        "event_name": "message.user",
        "seq": 11,
        "occurred_at_ms": AT_MS,
        "payload": {
            "role": "user",
            "message_id": "msg-11",
            "display_text": "[image:image/jpeg workspace/user/files/photo.png]",
            "metadata": {
                "attachments": [
                    {"path": "workspace/user/files/photo.png", "mime_type": "image/jpeg"}
                ]
            },
        },
    }
    assistant = chat_event(12, text="这是一张猫的照片。", reply_to_message_id="msg-11")
    frames = [[old], [user_upload, assistant]]
    polls = 0

    def respond(method, *, body=None, timeout=None, **kwargs):
        nonlocal polls
        if method != "chat.history":
            return wire.respond(method, body=body, **kwargs)
        events = frames[min(polls, len(frames) - 1)]
        polls += 1
        return {"chat_events": list(reversed(events))}

    wire.call_json.side_effect = respond
    reply = await gateway.send_message(
        "",
        attachments=[
            Attachment(
                kind=AttachmentKind.IMAGE,
                filename="photo.png",
                mime_type="image/jpeg",
                local_path=str(img_path),
                size_bytes=len(img_bytes),
            )
        ],
    )
    wire._open.assert_called_once_with(
        "chat.stream",
        body={
            "items": [
                {
                    "type": "image",
                    "mime_type": "image/jpeg",
                    "data_base64": base64.b64encode(img_bytes).decode("ascii"),
                    "filename": "photo.png",
                }
            ],
            "node_id": "unit-node",
            "capabilities": {},
        },
    )
    assert reply.text == "这是一张猫的照片。" and not reply.timed_out


async def test_gateway_send_message_uploads_large_file_through_rpc_and_sends_file_ref(
    settings, wire, monkeypatch, tmp_path
):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(media_module, "_FILE_REF_THRESHOLD_BYTES", 32)
    monkeypatch.setattr(media_module, "_FS_UPLOAD_CHUNK_BYTES", 64)
    monkeypatch.setenv("MUSE_NODE_ID", "unit-node")
    gateway = MuseGateway(settings)

    doc_bytes = b"hello large document content 1234567890!"
    doc_path = tmp_path / "notes.txt"
    doc_path.write_bytes(doc_bytes)

    fs_calls: list[tuple[str, dict]] = []
    old = chat_event(20, text="旧消息")
    user_upload = chat_event(21, "user", "总结文件")
    assistant = chat_event(22, text="已读取文件内容。", reply_to_message_id="msg-21")
    frames = [[old], [user_upload, assistant]]
    polls = 0

    def respond(method, *, body=None, timeout=None, **kwargs):
        nonlocal polls
        if method.startswith("fs."):
            fs_calls.append((method, body))
            return {"ok": True}
        if method != "chat.history":
            return wire.respond(method, body=body, **kwargs)
        events = frames[min(polls, len(frames) - 1)]
        polls += 1
        return {"chat_events": list(reversed(events))}

    wire.call_json.side_effect = respond
    reply = await gateway.send_message(
        "总结文件",
        attachments=[
            Attachment(
                kind=AttachmentKind.FILE,
                filename="notes.txt",
                mime_type="text/plain",
                local_path=str(doc_path),
                size_bytes=len(doc_bytes),
            )
        ],
    )
    # Fits in a single fs.write chunk (40 <= 64) -> writes directly to destination without fs.rename.
    assert len(fs_calls) == 1 and fs_calls[0][0] == "fs.write"
    written_path = fs_calls[0][1]["path"]
    assert written_path.startswith("workspace/user/files/notes_0_")
    assert written_path.endswith(".txt")
    assert base64.b64decode(fs_calls[0][1]["data_base64"]) == doc_bytes
    assert fs_calls[0][1]["overwrite"] is True and fs_calls[0][1]["append"] is False
    wire._open.assert_called_once_with(
        "chat.stream",
        body={
            "items": [
                {"type": "text", "text": "总结文件"},
                {
                    "type": "file_ref",
                    "mime_type": "text/plain",
                    "path": written_path,
                    "filename": "notes.txt",
                },
            ],
            "node_id": "unit-node",
            "capabilities": {},
        },
    )
    assert reply.text == "已读取文件内容。" and not reply.timed_out


async def test_gateway_upload_file_direct_to_workspace(settings, wire, tmp_path):
    gateway = MuseGateway(settings)
    sample = tmp_path / "spec.md"
    payload = b"# MuseConnect Upload Test\n"
    sample.write_bytes(payload)

    calls: list[tuple[str, dict]] = []
    wire.call_json.side_effect = lambda method, *, body=None, timeout=None: (
        calls.append((method, body)) or {"ok": True}
    )

    info = await gateway.upload_file(sample, "spec.md", mime_type="text/markdown")
    assert info.filename == "spec.md"
    assert info.kind == AttachmentKind.FILE
    assert info.mime_type == "text/markdown"
    assert info.source_ref.startswith("sandbox://workspace/user/files/spec_0_")
    assert info.source_ref.endswith(".md")
    fs_calls = [(method, body) for method, body in calls if method.startswith("fs.")]
    assert len(fs_calls) == 1 and fs_calls[0][0] == "fs.write"
    assert base64.b64decode(fs_calls[0][1]["data_base64"]) == payload


async def test_gateway_send_progress_final_quiet_and_late_media(settings, wire, monkeypatch):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.01)
    monkeypatch.setenv("MUSE_NODE_ID", "unit-node")
    settings = settings.model_copy(
        update={"muse_reply_quiet_sec": 0.06, "muse_media_quiet_sec": 0.12}
    )
    gateway = MuseGateway(settings)
    old = chat_event(10, text="上一轮的答案")
    user = chat_event(11, "user", "画一张图")
    draft = chat_event(12, text="正在渲染图像…", status=None)
    final = chat_event(12, text="完成了，见附件。", reply_to_message_id="msg-11")
    push = chat_event(13, text="另一个定时任务结束", reply_to_message_id="msg-13")
    late_media = {
        "event_name": "delta.presentation",
        "seq": 14,
        "occurred_at_ms": AT_MS,
        "reply_to_message_id": "msg-12",
        "payload": {
            "role": "assistant",
            "message_id": "widget-14",
            "display_text": "预览",
            "data": {"images": [{"path": "sandbox://workspace/late.png", "mime": "image/png"}]},
        },
    }
    frames = [
        [old],
        [user, draft],
        [user, draft],
        [user, final, push],
        [user, final, push, late_media],
    ]
    poll_count = 0
    media_seen_at = 0.0

    def respond(method, *, body=None, timeout=None, **kwargs):
        nonlocal poll_count, media_seen_at
        if method != "chat.history":
            return wire.respond(method, body=body, **kwargs)
        assert body["session_id"] == "side"
        if body["limit"] == gateway_module._PAGE_SIZE:
            assert 0 < timeout <= 2
        if poll_count == 4:
            media_seen_at = time.monotonic()
        events = frames[min(poll_count, 4)]
        poll_count += 1
        return {"chat_events": list(reversed(events))}

    wire.call_json.side_effect = respond
    progress = AsyncMock()
    reply = await gateway.send_message("画一张图", session_id="side", on_progress=progress)
    wire._open.assert_called_once_with(
        "chat.stream",
        body={
            "items": [{"type": "text", "text": "画一张图"}],
            "node_id": "unit-node",
            "capabilities": {},
            "session_id": "side",
        },
    )
    assert reply.text == "完成了，见附件。" and not reply.timed_out
    assert [m.seq for m in reply.messages] == [12, 14] and reply.last_seq == 14
    assert reply.commentaries == ["正在渲染图像…"]
    assert progress.await_args_list == [call("正在渲染图像…"), call("完成了，见附件。")]
    assert len(reply.attachments) == 1 and reply.attachments[0].kind == AttachmentKind.IMAGE
    assert time.monotonic() - media_seen_at >= 0.12
    assert len((await gateway.get_history("side"))[-1].attachments) == 1
    wire.download_file.assert_called_once_with("/media/raw/workspace/late.png")


async def test_gateway_text_reply_settles_without_waiting_media_quiet_window(
    settings, wire, monkeypatch
):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.01)
    settings = settings.model_copy(
        update={"muse_reply_quiet_sec": 0.05, "muse_media_quiet_sec": 5.0}
    )
    gateway = MuseGateway(settings)
    old = chat_event(10, text="旧消息")
    user = chat_event(11, "user", "你是一只猫娘")
    draft = chat_event(12, text="好的，记", status=None)
    final = chat_event(12, text="好的，记住了喵~", reply_to_message_id="msg-11")
    frames = [[old], [user, draft], [user, final]]
    poll_count = 0

    def respond(method, *, body=None, **kwargs):
        nonlocal poll_count
        if method != "chat.history":
            return wire.respond(method, body=body, **kwargs)
        events = frames[min(poll_count, len(frames) - 1)]
        poll_count += 1
        return {"chat_events": list(reversed(events))}

    wire.call_json.side_effect = respond
    progress = AsyncMock()
    started = time.monotonic()
    reply = await gateway.send_message("你是一只猫娘", on_progress=progress)
    elapsed = time.monotonic() - started
    assert reply.text == "好的，记住了喵~" and not reply.timed_out
    assert progress.await_args_list == [call("好的，记"), call("好的，记住了喵~")]
    # Pure text replies must not stall for muse_media_quiet_sec (5.0s).
    assert elapsed < 1.0


async def test_gateway_collects_completed_commentary_without_draft_duplicates(settings, wire):
    gateway = MuseGateway(settings)
    wire.histories[None] = []
    events = [
        chat_event(1, "user", "go"),
        chat_event(2, text="工作步骤", channel="commentary", status=None),
        chat_event(3, text="部分内容", status=None),
        chat_event(4, text="完整内容", message_id="msg-3"),
        chat_event(5, text="临时过程标签", is_commentary=True),
        chat_event(6, text="另一条回复", message_id="msg-5"),
    ]
    wire._open.side_effect = lambda *_args, **_kwargs: wire.histories[None].extend(events)

    reply = await gateway.send_message("go")

    assert not reply.timed_out
    assert reply.text == "完整内容\n\n另一条回复"
    assert [m.seq for m in reply.messages] == [4, 6]
    assert [(m.seq, m.text) for m in reply.commentary_messages] == [(2, "工作步骤")]
    assert reply.commentaries == ["工作步骤", "部分内容", "临时过程标签"]
    assert [m.seq for m in await gateway.get_history()] == [1, 2, 3, 4, 5, 6]


async def test_gateway_interjection_waits_for_a_fresh_reply_to_an_attachment_only_echo(
    settings, wire, monkeypatch
):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(gateway_module, "_PAGE_SIZE", 2)
    gateway = MuseGateway(settings)
    sid = "side"
    wire.histories[sid] = [chat_event(10, text="previous turn")]
    first_answer, release_progress, stale_seen = (asyncio.Event() for _ in range(3))

    async def progress(text):
        if text == "first answer":
            first_answer.set()
            await release_progress.wait()
        elif text == "late answer to first prompt":
            stale_seen.set()

    def open_stream(method, *, body):
        assert method == "chat.stream" and body["session_id"] == sid
        if body["items"][0]["type"] == "text":
            wire.histories[sid].extend([
                chat_event(11, "user", "first"),
                chat_event(12, text="old draft", status=None),
                chat_event(13, text="first answer", reply_to_message_id="msg-11"),
            ])
        else:
            assert body["items"] == [{
                "type": "file", "filename": "notes.txt", "mime_type": "text/plain",
                "data_base64": "bm90ZXM=",
            }]
            wire.histories[sid].extend([
                chat_event(
                    14, "user", "[file:text/plain workspace/user/files/notes.txt]",
                    metadata={"attachments": [{"path": "workspace/user/files/notes.txt"}]},
                ),
                chat_event(15, text="late answer to first prompt", reply_to_message_id="msg-11"),
                chat_event(16, "system", "enough events to put the user echo on the previous page"),
            ])

    wire._open.side_effect = open_stream
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(gateway.send_message("first", session_id=sid, on_progress=progress))
        await first_answer.wait()
        assert await gateway.interject(
            "",
            session_id=sid,
            attachments=[Attachment(
                kind="file", filename="notes.txt", mime_type="text/plain", data_b64="bm90ZXM="
            )],
        )
        release_progress.set()
        await stale_seen.wait()
        assert not first.done()
        wire.histories[sid].append(
            chat_event(17, text="answer to the file", reply_to_message_id="msg-14")
        )

    reply = first.result()
    assert not reply.timed_out
    assert [m.seq for m in reply.messages] == [13, 15, 17]
    assert not reply.commentary_messages
    assert reply.last_seq == 17 and "answer to the file" in reply.text
    assert not await gateway.interject("after settle", session_id=sid)
    assert wire._open.call_count == 2


async def test_interjection_reserves_the_quiet_window_before_preparing_items(
    settings, wire, monkeypatch
):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.001)
    gateway = MuseGateway(settings)
    wire.histories[None] = []
    ready, release_progress = asyncio.Event(), asyncio.Event()
    preparing, release_items = asyncio.Event(), asyncio.Event()
    staging_update, unconfirmed_update = asyncio.Event(), asyncio.Event()
    prepare_items = gateway_module.prepare_outbound_items

    async def prepare(muse, text, attachments):
        if ready.is_set():
            preparing.set()
            await release_items.wait()
        return await prepare_items(muse, text, attachments)

    monkeypatch.setattr(gateway_module, "prepare_outbound_items", prepare)

    async def progress(text):
        if text == "first answer":
            ready.set()
            await release_progress.wait()
        elif text == "while staging":
            staging_update.set()
        elif text == "before the new echo":
            unconfirmed_update.set()

    def open_stream(_method, *, body):
        assert body["items"] == [{"type": "text", "text": "repeat"}]
        if not ready.is_set():
            wire.histories[None].extend([
                chat_event(1, "user", "repeat"),
                chat_event(2, text="first answer"),
            ])

    wire._open.side_effect = open_stream
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(gateway.send_message("repeat", on_progress=progress))
        await ready.wait()
        turn = gateway._turns[None]
        original_deadline = turn.deadline
        # On Windows 3.11 both sends can fall in one 15.6 ms clock tick.
        # Wait for measurable elapsed time before asserting a strict extension.
        loop = asyncio.get_running_loop()
        while loop.time() + turn.timeout <= original_deadline:
            await asyncio.sleep(time.get_clock_info("monotonic").resolution)
        follow_up = tasks.create_task(gateway.interject("repeat"))
        await preparing.wait()
        assert original_deadline < turn.deadline <= turn.hard_deadline
        wire.histories[None].append(chat_event(3, text="while staging"))
        release_progress.set()
        await staging_update.wait()
        assert not first.done()
        release_items.set()
        assert await follow_up
        wire.histories[None].append(chat_event(4, text="before the new echo"))
        await unconfirmed_update.wait()
        assert not first.done()
        wire.histories[None].extend([
            chat_event(5, "user", "repeat"),
            chat_event(6, text="second answer", reply_to_message_id="msg-5"),
        ])

    assert not first.result().timed_out
    assert [m.seq for m in first.result().messages] == [2, 3, 4, 6]
    assert wire._open.call_count == 2


async def test_gateway_rejected_interjection_keeps_the_original_reply(settings, wire, monkeypatch):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.001)
    gateway = MuseGateway(settings)
    wire.histories[None] = []
    ready, release = asyncio.Event(), asyncio.Event()

    async def progress(_text):
        ready.set()
        await release.wait()

    def open_stream(_method, *, body):
        if body["items"][0]["text"] == "second":
            raise sdk.GatewayError(503, "private response body")
        wire.histories[None].extend([
            chat_event(1, "user", "first"),
            chat_event(2, text="first answer", reply_to_message_id="msg-1"),
        ])

    wire._open.side_effect = open_stream
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(gateway.send_message("first", on_progress=progress))
        await ready.wait()
        with pytest.raises(MuseGatewayError, match=r"发送消息失败.*503") as exc:
            await gateway.interject("second")
        assert "private response" not in str(exc.value)
        release.set()

    assert first.result().text == "first answer" and not first.result().timed_out
    assert wire._open.call_count == 2


async def test_gateway_approvals_sentinel_401_does_not_invalidate_valid_cookie(settings, wire):
    gateway = MuseGateway(settings)
    await gateway.connect()

    def respond(method, *, body=None, **kwargs):
        if method == "egress.approvals":
            raise sdk.GatewayError(401, "sentinel unauthorized")
        if method == "chat.unread_count":
            return {"unread": 0}
        return wire.respond(method, body=body, **kwargs)

    wire.call_json.side_effect = respond
    assert await gateway.list_pending_approvals() == []
    status = await gateway.get_status()
    assert status.connected and status.authenticated


async def test_gateway_approvals_401_raises_auth_error_when_chat_also_unauthorized(settings, wire):
    gateway = MuseGateway(settings)
    await gateway.connect()

    def respond(method, *, body=None, **kwargs):
        if method in ("egress.approvals", "chat.unread_count"):
            raise sdk.GatewayError(401, "expired")
        return wire.respond(method, body=body, **kwargs)

    wire.call_json.side_effect = respond
    with pytest.raises(MuseAuthError):
        await gateway.list_pending_approvals()


async def test_gateway_reply_deadline_does_not_return_a_draft_as_final(settings, wire, monkeypatch):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.01)
    settings = settings.model_copy(update={"muse_reply_timeout_sec": 0.12})
    gateway = MuseGateway(settings)
    wire.histories[None] = [chat_event(5, text="旧答复")]
    wire._open.side_effect = lambda *args, **kw: wire.histories[None].append(
        chat_event(7, text="还在工作", status=None)
    )
    reply = await gateway.send_message("继续")
    assert reply.timed_out and not reply.text and not reply.messages
    assert reply.commentaries == ["还在工作"] and reply.last_seq == 0
    assert "session_id" not in wire._open.call_args.kwargs["body"]


async def test_gateway_main_polls_skip_background_updates_and_include_native_pushes(
    settings, wire, monkeypatch
):
    monkeypatch.setattr(gateway_module, "_PAGE_SIZE", 3)
    wire.histories[None] = [
        chat_event(1, text="已读"),
        chat_event(2, "user", "我已签到"),
        chat_event(3, text="计划提醒", reply_to_message_id="msg-3"),
        chat_event(4, text="后台更新", reply_to_message_id="msg-1"),
        chat_event(5, text="顶部后台更新") | {"reply_to_message_id": "msg-1"},
        chat_event(6, text="还没写完", status=None),
        chat_event(7, text="调研完成", data={"files": [{"path": "sandbox://workspace/plan.pdf"}]}),
    ]
    gateway = MuseGateway(settings)
    events = await gateway.poll_main_events(1)
    assert [m.seq for m in events] == [3, 7]
    assert events[1].attachments[0].mime_type == "application/pdf"
    wire.download_file.assert_called_once_with("/media/raw/workspace/plan.pdf")


async def test_gateway_approval_shapes_revision_and_choice_scope(settings, wire):
    latest = {
        "approval_id": "approval-1",
        "status": "pending",
        "requested_at_ms": AT_MS,
        "scope": {"session_scope_id": "side"},
        "category": "email",
        "message_revision": 4,
        "display": {
            "summary_title": "确认邮件",
            "short_explanation": "需要你的确认",
            "detail_rows": [{"label": "主题", "value": "调研结果"}],
        },
        "decision_options": [
            {"kind": "allow_once", "label_text": "本次允许"},
            {"kind": "allow_always", "label": {"kind": "允许此收件人", "scope": "recipient"}},
            {"kind": "allow_always", "scope": "connector", "label_text": "允许整个连接器"},
            "deny",
            None,
        ],
    }
    wire.responses.update(
        {
            "egress.approvals": {
                "pending_approvals": [
                    None,
                    {"status": "pending"},
                    latest,
                    {**latest, "requested_at_ms": AT_MS - 1, "display": {}},
                    {"approval_id": "expired-id", "request_expires_at_ms": 1},
                    {"approval_id": "decided-id", "status": "approved"},
                ]
            },
            "egress.approval": {"approval": latest},
            "egress.approval.decide": {"ok": True},
        }
    )
    gateway = MuseGateway(settings)
    (approval,) = await gateway.list_pending_approvals()
    assert approval.approval_id == "approval-1" and approval.title == "确认邮件"
    assert approval.session_id == "side" and approval.category == "email"
    assert approval.created_at == datetime.fromtimestamp(AT_MS / 1000, tz=UTC)
    assert approval.description == "需要你的确认\n主题：调研结果"
    assert [choice.id for choice in approval.choices] == [
        "allow_once@4",
        "allow_always:recipient@4",
        "allow_always:connector@4",
        "deny@4",
    ]
    with pytest.raises(MuseGatewayError, match="刷新"):
        await gateway.decide_approval("approval-1", "allow_always:recipient@3")
    assert not any(
        item.args[0] == "egress.approval.decide" for item in wire.call_json.call_args_list
    )
    decided = await gateway.decide_approval("approval-1", approval.choices[1].id)
    assert decided.status == "approved" and decided.decided_at is not None
    params = {"approval_id": "approval-1"}
    assert wire.call_json.call_args_list[-2:] == [
        call("egress.approval", path_params=params),
        call(
            "egress.approval.decide",
            path_params=params,
            body={
                "approval_id": "approval-1",
                "decision": "allow_always",
                "notification_channel": "ui",
                "expected_message_revision": 4,
                "always_scope": "recipient",
                "allow_always_scope": "recipient",
            },
        ),
    ]
    await gateway.decide_approval("approval-1", "approve")
    assert wire.call_json.call_args.kwargs["body"]["decision"] == "allow_once"


async def test_cancelled_sdk_read_keeps_transport_serialized(settings, wire):
    gateway = MuseGateway(settings)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    overlapped = []

    def respond(method, **kwargs):
        if method == "chat.history":
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=2)
        if method == "sessions.list":
            overlapped.append(not release.is_set())
        return wire.respond(method, **kwargs)

    wire.call_json.side_effect = respond
    first = asyncio.create_task(gateway.get_history())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        next_call = asyncio.create_task(gateway.list_sessions())
        await asyncio.sleep(0.02)
        assert not next_call.done()
    finally:
        release.set()
    assert (await next_call)[0].is_main
    assert overlapped == [False]


async def test_same_chat_sends_serialize_without_blocking_approval(settings, wire, monkeypatch):
    monkeypatch.setattr(gateway_module, "_POLL_INTERVAL", 0.01)
    gateway = MuseGateway(settings)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    approval = {"approval_id": "waiting", "status": "pending"}
    wire.responses.update(
        {"egress.approvals": {"pending_approvals": [approval]}, "egress.approval": approval}
    )
    wire.histories[None] = []

    def open_stream(method, *, body):
        prompt = body["items"][0]["text"]
        if prompt == "first":
            wire.histories[None].append(chat_event(1, "user", prompt))
            loop.call_soon_threadsafe(started.set)
        else:
            wire.histories[None].extend(
                [chat_event(3, "user", prompt), chat_event(4, text="second reply")]
            )

    def respond(method, **kwargs):
        if method == "egress.approval.decide":
            wire.histories[None].append(chat_event(2, text="first reply after approval"))
            return {"ok": True}
        return wire.respond(method, **kwargs)

    wire._open.side_effect = open_stream
    wire.call_json.side_effect = respond
    async with asyncio.TaskGroup() as sends:
        first = sends.create_task(gateway.send_message("first"))
        await asyncio.wait_for(started.wait(), timeout=1)
        second = sends.create_task(gateway.send_message("second"))
        (waiting,) = await asyncio.wait_for(gateway.list_pending_approvals(), timeout=1)
        assert wire._open.call_count == 1
        assert (await gateway.decide_approval(waiting.approval_id, "approve")).status == "approved"
    assert (first.result().text, second.result().text) == (
        "first reply after approval",
        "second reply",
    )


async def test_mock_sessions_history_progress_and_cookie(settings):
    gateway = MockMuseGateway(settings)
    assert (await gateway.connect()).mock_mode
    main, side = await gateway.list_sessions()
    assert main.is_main and main.session_id is None and side.title == "项目调研"
    assert "你好" in (await gateway.get_history())[0].text
    session = await gateway.create_session("交付讨论")
    progress = AsyncMock()
    attachment = Attachment(kind="file", filename="清单.txt")
    reply = await gateway.send_message(
        "整理任务", session_id=session.session_id, attachments=[attachment], on_progress=progress
    )
    assert "交付讨论" in reply.text and "整理任务" in reply.text and "清单.txt" in reply.text
    progress.assert_awaited_once_with("正在检索与整理结果…")
    history = await gateway.get_history(session.session_id)
    assert [m.role for m in history] == ["user", "assistant", "assistant"]
    assert history[1].is_commentary and history[-1].seq == reply.last_seq
    assert history[0].attachments == [attachment]
    assert (await gateway.get_history(session.session_id, 1)) == reply.messages
    assert "整理任务" in (await gateway.send_message("接着来", session_id=session.session_id)).text
    for cookie in ("", "  ", "invalid"):
        with pytest.raises(MuseAuthError):
            await gateway.update_cookie(cookie)
    assert (await gateway.update_cookie("offline-cookie")).authenticated
    assert not settings.cookies_file.exists()


async def test_mock_image_is_decodable_png_and_approvals_are_actionable(settings):
    gateway = MockMuseGateway(settings)
    reply = await gateway.send_message("画一张图，然后发邮件，走审批")
    (file,) = reply.attachments
    path = Path(file.local_path)
    data = path.read_bytes()
    assert file.kind == AttachmentKind.IMAGE and file.mime_type == "image/png"
    assert path.parent == settings.media_dir and file.url == f"/api/media/{path.name}"
    assert file.size_bytes == len(data) and data.startswith(b"\x89PNG\r\n\x1a\n")
    chunks = {}
    pos = 8
    while pos < len(data):
        size, name = struct.unpack_from(">I4s", data, pos)
        contents = data[pos + 8 : pos + 8 + size]
        assert zlib.crc32(name + contents) == struct.unpack_from(">I", data, pos + 8 + size)[0]
        chunks[name] = contents
        pos += size + 12
    width, height, depth, color, *_ = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert depth == 8 and color == 2 and chunks[b"IEND"] == b""
    assert len(zlib.decompress(chunks[b"IDAT"])) == height * (1 + width * 3)

    (approval,) = await gateway.list_pending_approvals()
    assert approval.status == "pending" and "邮件" in approval.description
    assert (await gateway.decide_approval(approval.approval_id, "approve")).status == "approved"
    assert await gateway.list_pending_approvals() == []
    other = gateway.enqueue_approval("发送确认", "另一封邮件")
    with pytest.raises(MuseGatewayError):
        await gateway.decide_approval(other.approval_id, "arbitrary")
    assert (await gateway.decide_approval(other.approval_id, "deny")).status == "denied"


def make_watcher(gateway, store, **kwargs):
    return MuseWatcher(
        gateway,
        store,
        **{
            "on_proactive_message": AsyncMock(),
            "on_approval": AsyncMock(),
            "on_auth_error": AsyncMock(),
            **kwargs,
        },
    )


async def test_watcher_marks_only_new_items_and_recovers_cursor_after_restart(settings, store):
    gateway = MockMuseGateway(settings)
    old = gateway.enqueue_proactive_message("历史消息")
    watcher = make_watcher(gateway, store)
    await watcher.poll_once()
    assert await store.get_kv("muse:main_last_seq") == str(old.seq)
    watcher.on_proactive_message.assert_not_awaited()

    already_sent = gateway.enqueue_proactive_message("已由 QQ 发出")
    await store.mark_event_handled(f"main:seq:{already_sent.seq}", origin_channel="qq")
    new = gateway.enqueue_proactive_message("新的提醒")
    approval = gateway.enqueue_approval("确认", "新的审批")
    await watcher.poll_once()
    await watcher.poll_once()
    watcher.on_proactive_message.assert_awaited_once_with(new)
    watcher.on_approval.assert_awaited_once_with(approval)
    assert await store.get_kv("muse:main_last_seq") == str(new.seq)

    new_after_restart = gateway.enqueue_proactive_message("停机期间的提醒")
    restarted = make_watcher(gateway, store)
    await restarted.poll_once()
    restarted.on_proactive_message.assert_awaited_once_with(new_after_restart)
    restarted.on_approval.assert_not_awaited()


async def test_watcher_only_alerts_once_per_auth_episode(settings, store, monkeypatch):
    gateway = MockMuseGateway(settings)
    watcher = make_watcher(gateway, store)
    polls = AsyncMock(
        side_effect=[
            MuseAuthError("过期"),
            MuseAuthError("过期"),
            MuseGatewayError("网络短暂中断"),
            PollEventsResult(),
            MuseAuthError("再次过期"),
        ]
    )
    monkeypatch.setattr(gateway, "poll_session_events", polls)
    for _ in range(5):
        await watcher.poll_once()
    assert watcher.on_auth_error.await_args_list == [call("过期"), call("再次过期")]


async def test_watcher_background_task_resumes_after_network_error(settings, store, monkeypatch):
    gateway = MockMuseGateway(settings)
    delivered = asyncio.Event()
    observed = []
    real_poll = gateway.poll_session_events
    monkeypatch.setattr(
        gateway, "poll_session_events", AsyncMock(side_effect=MuseGatewayError("offline"))
    )

    async def callback(msg):
        observed.append(msg)
        delivered.set()

    watcher = make_watcher(gateway, store, on_proactive_message=callback, poll_interval=0.01)
    await watcher.start()
    try:
        monkeypatch.setattr(gateway, "poll_session_events", real_poll)
        new = gateway.enqueue_proactive_message("恢复后送达")
        await asyncio.wait_for(delivered.wait(), timeout=2)
        assert observed == [new]
        watcher.on_auth_error.assert_not_awaited()
    finally:
        await watcher.stop()
