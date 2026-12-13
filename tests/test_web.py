from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from muse_connect import __version__, main
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelType,
    ChatScope,
    GatewayStatus,
    MuseMessage,
    SessionBinding,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseGatewayError
from muse_connect.store import StateStore
from muse_connect.web import app as web_app
from muse_connect.web.app import AppContext, create_app
from tests.test_router import (
    FakeChannel,
    FakeMuse,
    FakeSTT,
    FakeTTS,
    handled,
    inbound,
    isolated_settings,
)

_TOKEN = "test-admin-key"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}


class StubWatcher:
    def __init__(
        self,
        muse: MuseClient,
        store: StateStore,
        *,
        on_proactive_message,
        on_approval,
        on_auth_error,
        poll_interval=2.5,
        **_extra,
    ) -> None:
        self.muse = muse
        self.store = store
        self.on_proactive_message = on_proactive_message
        self.on_approval = on_approval
        self.on_auth_error = on_auth_error
        self.poll_interval = poll_interval
        self.polls = 0
        self.cursor = 0

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def poll_once(self) -> None:
        self.polls += 1
        for message in await self.muse.poll_main_events(self.cursor):
            if await self.store.mark_event_handled(f"main:seq:{message.seq}", "watcher"):
                await self.on_proactive_message(message)
            self.cursor = message.seq
        for approval in await self.muse.list_pending_approvals():
            if await self.store.mark_event_handled(f"approval:{approval.approval_id}", "watcher"):
                await self.on_approval(approval)


def make_context(settings: Settings) -> AppContext:
    store = StateStore(settings.db_path)
    muse = FakeMuse()
    channels = ChannelRegistry()
    channels.register(FakeChannel(ChannelType.QQ))
    router = MessageRouter(settings, muse, store, channels)
    watcher = StubWatcher(
        muse,
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
    )
    return AppContext(settings, store, muse, channels, router, watcher)


@pytest.fixture
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, AppContext]]:
    context = make_context(isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN, ONEBOT_ENABLED=True))
    monkeypatch.setenv("MUSE_CONNECT_STATIC_DIR", str(tmp_path / "static"))

    @asynccontextmanager
    async def lifespan(_app):
        context.settings.ensure_dirs()
        await context.store.initialize()
        try:
            yield
        finally:
            await context.store.close()

    with TestClient(create_app(context, lifespan)) as client:
        yield client, context


def test_health_and_verify_contract(web: tuple[TestClient, AppContext]) -> None:
    client, _ = web
    assert client.get("/healthz").json() == {
        "ok": True,
        "version": __version__,
        "mock_mode": True,
        "auth_required": True,
    }
    ok = client.post("/api/auth/verify", json={"token": _TOKEN})
    assert ok.status_code == 200 and ok.json() == {"ok": True, "auth_required": True}
    invalid = client.post("/api/auth/verify", json={"token": "wrong"})
    assert invalid.status_code == 401 and invalid.json() == {"detail": "Invalid admin token"}


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("GET", "/api/status", None),
        ("POST", "/api/cookie", {"cookie": "anything"}),
        ("GET", "/api/chats", None),
        ("POST", "/api/chats", {"title": "新对话"}),
        ("GET", "/api/chats/messages", None),
        ("POST", "/api/chat/send", {"text": "消息"}),
        ("GET", "/api/approvals", None),
        ("POST", "/api/approvals/arbitrary/decide", {"decision": "approve"}),
        ("GET", "/api/activities", None),
        ("POST", "/api/mock/trigger", {"kind": "approval"}),
    ],
)
def test_only_bearer_auth_accepts_admin_requests_outside_events_and_media(
    web: tuple[TestClient, AppContext],
    method: str,
    url: str,
    body: dict | None,
) -> None:
    client, _ = web
    response = client.request(method, url, params={"token": _TOKEN}, json=body)
    assert response.status_code == 401 and response.json() == {"detail": "Invalid admin token"}


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "testclient", "192.0.2.1"])
def test_tokenless_mode_restricts_to_loopback(tmp_path: Path, host: str) -> None:
    context = make_context(isolated_settings(tmp_path))
    with TestClient(create_app(context), client=(host, 50000)) as client:
        response = client.post(
            "/api/auth/verify", json={"token": ""}, headers={"X-Forwarded-For": "127.0.0.1"}
        )
        assert client.get("/healthz").json()["auth_required"] is False
    if host == "192.0.2.1":
        assert response.status_code == 403 and "ADMIN_TOKEN" in response.json()["detail"]
    else:
        assert response.json() == {"ok": True, "auth_required": False}


def test_status_reports_live_config_pending_approvals_and_bindings(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    context.muse.enqueue_approval("批准", "请检查")
    assert client.portal is not None
    client.portal.call(
        context.store.upsert_binding,
        SessionBinding(
            conversation_key="qq:private:10",
            channel=ChannelType.QQ,
            chat_id="10",
            scope=ChatScope.PRIVATE,
        ),
    )
    response = client.get("/api/status", headers=_HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "version": __version__,
        "mock_mode": True,
        "gateway": context.muse.status_value.model_dump(mode="json"),
        "channels": [
            {"channel": "qq", "enabled": True, "connected": True, "detail": "Ready", "extra": {}},
            {
                "channel": "telegram",
                "enabled": False,
                "connected": False,
                "detail": "Disabled",
                "extra": {},
            },
        ],
        "media": {
            "stt_configured": False,
            "stt_model": "whisper-1",
            "tts_provider": "edge",
            "tts_configured": False,
            "tts_model": "",
            "tts_voice": "zh-CN-XiaoxiaoNeural",
            "tts_default_mode": "auto",
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
        },
        "push_targets": ["qq"],
        "proxy_configured": False,
        "proxy": {
            "enabled": False,
            "proxy_only": False,
            "default_proxy_masked": "",
            "source": "env",
        },
        "pending_approvals_count": 1,
        "active_bindings_count": 1,
    }


def test_cookie_update_validates_and_avoids_echoing_the_cookie(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    assert client.post("/api/cookie", headers=_HEADERS, json={"cookie": " "}).status_code == 400
    assert (
        client.post("/api/cookie", headers=_HEADERS, json={"cookie": "expired"}).status_code == 401
    )
    cookie = "hatch_sess=valid-sensitive-cookie"
    response = client.post("/api/cookie", headers=_HEADERS, json={"cookie": cookie})
    assert response.json() == {
        "ok": True,
        "gateway": context.muse.status_value.model_dump(mode="json"),
    }
    assert context.muse.cookies == [cookie]
    activity = client.get("/api/activities", headers=_HEADERS).json()["activities"]
    assert activity[-1]["kind"] == "auth" and cookie not in str(activity)


def test_list_and_create_sessions_including_bindings(web: tuple[TestClient, AppContext]) -> None:
    client, _ = web
    initial = client.get("/api/chats", headers=_HEADERS).json()
    assert set(initial) == {"sessions", "bindings"} and initial["bindings"] == []
    assert initial["sessions"][0] == {
        "session_id": None,
        "title": "Main Chat",
        "is_main": True,
        "updated_at_ms": 0,
        "pinned": True,
        "archived": False,
    }
    made = client.post("/api/chats", headers=_HEADERS, json={"title": "新侧边对话"}).json()
    assert made["session"]["session_id"] == "created-1" and made["session"]["title"] == "新侧边对话"
    assert client.get("/api/chats", headers=_HEADERS).json()["sessions"][-1] == made["session"]


def test_history_uses_exact_session_limit_and_public_attachment_fields(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    file = context.settings.media_dir / "demo 图.png"
    file.write_bytes(b"image")
    context.muse.histories[None] = [
        MuseMessage(
            seq=1,
            message_id="msg-1",
            text="Hello!",
            raw={"internal": "value"},
            attachments=[
                Attachment(
                    kind=AttachmentKind.IMAGE,
                    filename=file.name,
                    mime_type="image/png",
                    local_path=str(file),
                )
            ],
            created_at=datetime(2026, 12, 8, tzinfo=UTC),
        )
    ]
    response = client.get("/api/chats/messages", headers=_HEADERS)
    assert response.json() == {
        "session_id": None,
        "messages": [
            {
                "seq": 1,
                "message_id": "msg-1",
                "session_id": None,
                "role": "assistant",
                "text": "Hello!",
                "attachments": [
                    {
                        "kind": "image",
                        "filename": "demo 图.png",
                        "mime_type": "image/png",
                        "url": "/api/media/demo%20%E5%9B%BE.png",
                    }
                ],
                "choices": [],
                "is_commentary": False,
                "created_at": "2026-12-08T00:00:00Z",
            }
        ],
    }
    assert (
        client.get("/api/chats/messages?session_id=&limit=3", headers=_HEADERS).json()["session_id"]
        is None
    )
    assert client.get("/api/chats/messages?session_id=side-a&limit=2", headers=_HEADERS).json() == {
        "session_id": "side-a",
        "messages": [],
    }
    assert context.muse.history_queries == [(None, 40), (None, 3), ("side-a", 2)]


def test_history_cursor_requires_auth_and_paging_support(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    url = "/api/chats/messages?before_seq=17"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=_HEADERS).status_code == 501
    for invalid in ("0", "-1", "abc"):
        assert (
            client.get(f"/api/chats/messages?before_seq={invalid}", headers=_HEADERS).status_code
            == 422
        )
    assert not context.muse.history_queries


def test_chat_send_json_and_main_chat_dedup(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    response = client.post(
        "/api/chat/send", headers=_HEADERS, json={"text": "你好", "session_id": None}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload.keys() == {"reply", "interjected"} and payload["interjected"] is False
    reply = payload["reply"]
    assert set(reply) == {
        "session_id",
        "text",
        "messages",
        "attachments",
        "choices",
        "commentaries",
        "last_seq",
        "timed_out",
        "interjected",
    }
    assert reply["session_id"] is None and reply["text"] == context.muse.reply_text
    assert (
        reply["commentaries"] == ["正在查找资料"]
        and reply["last_seq"] == 14
        and reply["timed_out"] is False
        and reply["interjected"] is False
    )
    assert context.muse.sends == [("你好", None, [])]
    assert client.portal is not None
    assert client.portal.call(handled, context.store) == {
        f"main:seq:{seq}": "web" for seq in (11, 13, 14)
    }
    client.post(
        "/api/mock/trigger", headers=_HEADERS, json={"kind": "proactive", "text": "计划提醒"}
    )
    pushes = [
        event
        for event in client.get("/api/activities", headers=_HEADERS).json()["activities"]
        if event["kind"] == "push"
    ]
    assert [event["detail"] for event in pushes] == ["计划提醒"]


def test_chat_send_multipart_saves_multiple_files_and_serves_them(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    response = client.post(
        "/api/chat/send",
        headers=_HEADERS,
        data={"text": "", "session_id": "side-a"},
        files=[
            ("files", ("../photo.png", b"\x89PNG\r\n", "image/png")),
            ("files", ("note.txt", b"notes", "text/plain")),
        ],
    )
    assert response.status_code == 200
    assert response.json()["reply"]["session_id"] == "side-a"
    [(text, session_id, attachments)] = context.muse.sends
    assert not text and session_id == "side-a"
    image, note = attachments
    assert (image.kind, image.filename, note.kind, note.filename) == (
        AttachmentKind.IMAGE,
        "photo.png",
        AttachmentKind.FILE,
        "note.txt",
    )
    for attachment, data in ((image, b"\x89PNG\r\n"), (note, b"notes")):
        path = Path(attachment.local_path)
        assert path.parent == context.settings.media_dir and path.read_bytes() == data
        media = client.get(f"/api/media/{path.name}", params={"token": _TOKEN})
        assert media.status_code == 200 and media.content == data
    assert client.portal is not None
    keys = client.portal.call(handled, context.store)
    assert keys and all(key.startswith("session:") for key in keys)


def test_malformed_send_and_upstream_failures_return_useful_errors(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    for body in ({"text": ""}, {"text": []}, {"text": "hi", "session_id": [0]}):
        assert client.post("/api/chat/send", headers=_HEADERS, json=body).status_code == 400
    assert client.post("/api/chat/send", headers=_HEADERS, content="plain").status_code == 415
    assert not context.muse.sends
    for error, code in [
        (MuseAuthError("upstream secret"), 401),
        (MuseGatewayError("upstream secret"), 502),
    ]:
        context.muse.error = error
        response = client.post("/api/chat/send", headers=_HEADERS, json={"text": "请求"})
        assert response.status_code == code and "upstream secret" not in response.text


def test_approval_decision_activities_limit_and_mock_gate(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    trigger = client.post(
        "/api/mock/trigger",
        headers=_HEADERS,
        json={
            "kind": "approval",
            "title": "发送记录",
            "text": "审批说明",
        },
    )
    assert trigger.json() == {"ok": True} and context.watcher.polls == 1
    [pending] = client.get("/api/approvals", headers=_HEADERS).json()["approvals"]
    assert (
        pending["status"] == "pending"
        and pending["title"] == "发送记录"
        and pending["description"] == "审批说明"
    )
    approval_id = pending["approval_id"]
    result = client.post(
        f"/api/approvals/{approval_id}/decide", headers=_HEADERS, json={"decision": "deny"}
    ).json()
    assert result["approval"]["status"] == "denied"
    assert context.muse.decisions == [(approval_id, "deny")]
    assert client.get("/api/approvals", headers=_HEADERS).json() == {"approvals": []}
    events = client.get("/api/activities", headers=_HEADERS).json()["activities"]
    assert [event["title"] for event in events] == ["Muse 请求审批", "已提交审批决定"]
    assert client.get("/api/activities?limit=1", headers=_HEADERS).json() == {
        "activities": events[-1:]
    }
    context.settings.muse_connect_mock = False
    response = client.post(
        "/api/mock/trigger", headers=_HEADERS, json={"kind": "proactive", "text": "未启用"}
    )
    assert response.status_code == 404 and context.watcher.polls == 1


def test_media_requires_auth_and_rejects_traversal(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    (context.settings.media_dir / "demo.png").write_bytes(b"image-data")
    (context.settings.data_dir / "private.txt").write_text("private", encoding="utf-8")
    assert client.get("/api/media/demo.png").status_code == 401
    image = client.get(
        "/api/media/demo.png", headers={"Authorization": "Bearer wrong"}, params={"token": _TOKEN}
    )
    assert (
        image.status_code == 200
        and image.content == b"image-data"
        and image.headers["content-type"] == "image/png"
    )
    for part in ("missing.png", "%2e%2e%2fprivate.txt", "%2e%2e%5cprivate.txt", "%2e%2e"):
        assert client.get("/api/media/" + part, headers=_HEADERS).status_code == 404
    (context.settings.media_dir / "demo.html").write_text("<h1>uploaded</h1>", encoding="utf-8")
    page = client.get("/api/media/demo.html", headers=_HEADERS)
    assert page.headers["content-disposition"].startswith("attachment;")


def test_media_symlink_cannot_escape_data_directory(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    secret = context.settings.data_dir / "secret.txt"
    secret.write_text("private", encoding="utf-8")
    try:
        (context.settings.media_dir / "alias.txt").symlink_to(secret)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    assert client.get("/api/media/alias.txt", headers=_HEADERS).status_code == 404


async def test_sse_activity_ping_and_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(isolated_settings(tmp_path, ADMIN_TOKEN=_TOKEN))
    await context.store.initialize()
    app = create_app(context)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await incoming.put({"type": "http.request", "body": b"", "more_body": False})
    monkeypatch.setattr(web_app, "_HEARTBEAT_SECONDS", 0.05)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/events",
        "raw_path": b"/api/events",
        "query_string": f"token={_TOKEN}".encode(),
        "root_path": "",
        "headers": [],
        "client": ("192.0.2.1", 1234),
        "server": ("localhost", 8080),
    }
    task = asyncio.create_task(app(scope, incoming.get, queue.put))
    try:
        start = await asyncio.wait_for(queue.get(), timeout=2)
        assert start["status"] == 200 and dict(start["headers"])[b"content-type"].startswith(
            b"text/event-stream"
        )
        activity = await context.store.record_activity(
            kind="push", title="最新通知", detail="一行\n二行"
        )
        frames = set()
        async with asyncio.timeout(2):
            while len(frames) < 2:
                frames.add((await queue.get())["body"].decode())
        assert "event: ping\ndata: {}\n\n" in frames
        event_frame = next(frame for frame in frames if frame.startswith("event: activity"))
        assert event_frame == "event: activity\ndata: " + activity.model_dump_json() + "\n\n"
        assert json.loads(event_frame.splitlines()[1][6:])["detail"] == "一行\n二行"
    finally:
        await incoming.put({"type": "http.disconnect"})
        await asyncio.wait_for(task, timeout=2)
        await context.store.close()
    assert not context.store._subscribers


def test_sse_requires_valid_token(web: tuple[TestClient, AppContext]) -> None:
    client, _ = web
    assert client.get("/api/events?token=wrong").status_code == 401


def test_websocket_delegates_to_onebot_without_web_bearer_auth(
    web: tuple[TestClient, AppContext],
) -> None:
    client, context = web
    with pytest.raises(WebSocketDisconnect) as rejected, client.websocket_connect("/onebot/v11/ws"):
        pytest.fail("WebSocket unexpectedly accepted")
    assert rejected.value.code == 1008

    class StubOneBot(FakeChannel):
        async def handle_reverse_ws(self, websocket: WebSocket) -> None:
            assert websocket.query_params["access_token"] == "onebot-key"
            await websocket.accept()
            await websocket.send_json({"delegated": True})
            await websocket.close()

    context.onebot_adapter = StubOneBot(ChannelType.QQ)
    with client.websocket_connect("/onebot/v11/ws?access_token=onebot-key") as socket:
        assert socket.receive_json() == {"delegated": True}


def test_spa_fallback_and_static_assets(web: tuple[TestClient, AppContext]) -> None:
    client, context = web
    assert "Web 控制台尚未构建" in client.get("/").text
    directory = context.settings.data_dir / "static"
    (directory / "assets").mkdir(parents=True)
    (directory / "index.html").write_text("<!doctype html><title>beUI</title>", encoding="utf-8")
    (directory / "assets" / "app.js").write_text('console.log("beUI");', encoding="utf-8")
    assert (
        client.get("/").text
        == client.get("/chats/side-a").text
        == "<!doctype html><title>beUI</title>"
    )
    assert client.get("/assets/app.js").text == 'console.log("beUI");'
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/api/missing").status_code == 404


def test_runtime_wires_and_stops_services_with_fake_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    class RuntimeMuse(FakeMuse):
        def __init__(self, settings: Settings) -> None:
            super().__init__()
            self.settings = settings

        async def connect(self) -> GatewayStatus:
            calls.append("muse.start")
            return await super().connect()

        async def close(self) -> None:
            calls.append("muse.stop")

    class RuntimeOneBot(FakeChannel):
        def __init__(self, settings: Settings, *, proxy_manager) -> None:
            super().__init__(ChannelType.QQ)
            self.settings = settings
            self.proxy_manager = proxy_manager

        async def start(self) -> None:
            calls.append("qq.start")
            await super().start()

        async def stop(self) -> None:
            calls.append("qq.stop")
            await super().stop()

    class RuntimeTelegram(FakeChannel):
        def __init__(self, settings: Settings, *, proxy_manager) -> None:
            super().__init__(ChannelType.TELEGRAM)
            self.settings = settings
            self.proxy_manager = proxy_manager

        async def start(self) -> None:
            calls.append("telegram.start")
            await super().start()

        async def stop(self) -> None:
            calls.append("telegram.stop")
            await super().stop()

    class RuntimeWatcher(StubWatcher):
        async def start(self) -> None:
            calls.append("watcher.start")

        async def stop(self) -> None:
            calls.append("watcher.stop")

    for module, name, implementation in (
        ("muse.mock", "MockMuseGateway", RuntimeMuse),
        ("muse.watcher", "MuseWatcher", RuntimeWatcher),
        ("media.stt", "STTClient", FakeSTT),
        ("media.tts", "TTSClient", FakeTTS),
        ("channels.onebot_v11", "OneBotV11Adapter", RuntimeOneBot),
        ("channels.telegram", "TelegramAdapter", RuntimeTelegram),
    ):
        qualified = f"muse_connect.{module}"
        stub = ModuleType(qualified)
        setattr(stub, name, implementation)
        monkeypatch.setitem(sys.modules, qualified, stub)

    settings = isolated_settings(
        tmp_path, ONEBOT_ENABLED=True, TELEGRAM_ENABLED=True, MUSE_WATCH_INTERVAL_SEC=7
    )
    app = main.build_runtime(settings)
    context = app.state.context
    with TestClient(app) as client:
        assert calls == ["muse.start", "qq.start", "telegram.start", "watcher.start"]
        assert context.watcher.poll_interval == 7
        assert context.onebot_adapter is context.channels.get(ChannelType.QQ)
        assert context.onebot_adapter.proxy_manager is context.proxy_manager
        assert context.channels.get(ChannelType.TELEGRAM).proxy_manager is context.proxy_manager
        assert context.stt.proxy_manager is context.tts.proxy_manager is context.proxy_manager
        assert client.portal is not None
        client.portal.call(context.onebot_adapter.emit_inbound, inbound("通过已注册的入站处理器"))
        assert context.muse.sends[0][1] is None
        assert client.portal.call(context.watcher.muse.poll_main_events, 0)
    assert calls[-4:] == ["watcher.stop", "telegram.stop", "qq.stop", "muse.stop"]
    with pytest.raises(RuntimeError, match="not initialized"):
        _ = context.store.conn
    assert not settings.db_path.exists()


@pytest.mark.parametrize("direction", ["< %s", "> %s"])
def test_uvicorn_debug_log_excludes_login_screen_frames(direction: str) -> None:
    record = logging.LogRecord(
        "uvicorn.error", logging.DEBUG, "example.py", 1, direction, ("private-frame",), None
    )
    assert not main._WebSocketLogFilter().filter(record)


def test_uvicorn_websocket_handshakes_omit_query_credentials() -> None:
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "example.py",
        1,
        '%s - "WebSocket %s" [accepted]',
        ("localhost", "/onebot/v11/ws?access_token=private"),
        None,
    )
    assert main._WebSocketLogFilter().filter(record)
    assert record.getMessage() == 'localhost - "WebSocket /onebot/v11/ws" [accepted]'


def test_cli_run_login_status_and_doctor_use_correct_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = isolated_settings(
        tmp_path, MUSE_CONNECT_MOCK=False, HTTPS_PROXY="http://user:secret@localhost:1234"
    )
    monkeypatch.setattr(main, "Settings", lambda: settings)
    calls = []
    monkeypatch.setattr(main, "build_runtime", lambda supplied: supplied)
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    monkeypatch.setattr(
        sys, "argv", ["muse-connect", "run", "--mock", "--host", "127.0.0.1", "--port", "9000"]
    )
    assert main.cli() == 0
    runtime, server = calls[0]
    assert runtime.muse_connect_mock and server["host"] == "127.0.0.1" and server["port"] == 9000
    assert server["access_log"] is False

    muse = FakeMuse()
    monkeypatch.setattr(main, "_build_gateway", lambda supplied, *, proxy_manager: muse)
    monkeypatch.setattr(main.getpass, "getpass", lambda prompt: "hatch_sess=private")
    monkeypatch.setattr(sys, "argv", ["muse-connect", "login"])
    assert main.cli() == 0 and muse.cookies == ["hatch_sess=private"]
    assert "private" not in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["muse-connect", "login", "expired"])
    assert main.cli() == 1 and "Cookie" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["muse-connect", "status"])
    assert main.cli() == 0 and json.loads(capsys.readouterr().out)["vm_id"] == "vm-demo"
    monkeypatch.setattr(sys, "argv", ["muse-connect", "doctor"])
    assert main.cli() == 1  # Real mode has no saved/configured cookie in the isolated directory.
    output = capsys.readouterr().out
    assert all(
        check in output
        for check in ("Python", "muse-cli", "ffmpeg", "Cookie 文件", "代理", "QQ", "Telegram")
    )
    assert "user:secret" not in output
