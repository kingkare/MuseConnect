"""ACP v1 contracts across builder, stdio, transport, and admin REST boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import acp
import httpx
import pytest
from acp import schema as s
from fastapi.testclient import TestClient

from muse_connect import __version__, main
from muse_connect.acp import context as acp_context
from muse_connect.acp import server
from muse_connect.acp.context import (
    AcpSessionRecord,
    AcpSessionStore,
    AcpThreadRegistry,
    HistoryTurn,
    WarmThreadPool,
    build_fallback_handoff,
    expand_prompt_blocks,
    extract_prompt_attachments,
    load_project_instructions,
    should_compact,
)
from muse_connect.acp.mcp_hub import McpToolDescriptor
from muse_connect.acp.prompts import (
    LOCAL_TOOLS,
    build_cloud_muse_prompt,
    build_compaction_prompt,
    build_local_coding_prompt,
    format_tool_result_message,
)
from muse_connect.acp.security import SecurityPolicy
from muse_connect.acp.tools import ToolExecutionResult
from muse_connect.acp.transport import (
    AcpMuseTransport,
    DeltaCallback,
    LocalMuseAcpTransport,
    RemoteBridgeAcpTransport,
)
from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.models import AcpRemoteThread, ChannelStatus, ChannelType, MuseReply, utc_now
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.proxy import PROXY_KV_KEY, ProxyConfig, ProxyRequiredError
from muse_connect.store import StateStore
from muse_connect.web.app import create_app

TOKEN = "bridge-test-admin"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def isolated_settings(tmp_path: Path, **options: Any) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "MUSE_CONNECT_DATA_DIR": tmp_path / "data",
            "MUSE_CONNECT_MOCK": True,
            "ADMIN_TOKEN": TOKEN,
            "PROXY_ENABLED": False,
            "PROXY_ONLY": False,
            "ACP_WARM_POOL_SIZE": 0,
            "ACP_PROJECT_INSTRUCTIONS": False,
            "ACP_REMOTE_URL": "",
            "TELEGRAM_ENABLED": False,
            "ONEBOT_ENABLED": False,
            **options,
        },
    )


def test_prompts_include_local_mcp_and_orchestration_tools() -> None:
    tool = McpToolDescriptor(
        "mcp__project__lookup",
        "project",
        "lookup",
        "Look up files",
        {"type": "object", "properties": {"id": {"type": "integer"}}},
        True,
    )
    text = build_local_coding_prompt("Choose a small patch.", [tool])
    assert len(LOCAL_TOOLS) == 10
    assert all(f'<muse_tool name="{name}">' in text for name in LOCAL_TOOLS)
    assert '"status": "pending"' in text and "in_progress" in text and "completed" in text
    assert "task_done" in text and "modified_files" in text
    assert "Choose a small patch." in text and f'<muse_tool name="{tool.qualified_name}">' in text
    assert '"integer"' in text
    assert build_cloud_muse_prompt("  intact  ") == "  intact  "
    assert "<muse_tool" not in build_cloud_muse_prompt("Continue", handoff="Earlier notes")
    assert "Open work and next action" in build_compaction_prompt("Save the next step.")

    result = ToolExecutionResult(False, "exit", "--- a\n+++ b", {"exit_code": 1})
    rendered = format_tool_result_message("run_shell", result)
    assert rendered.startswith("[ERROR] run_shell\nexit")
    assert '"exit_code": 1' in rendered and "--- a\n+++ b" in rendered
    assert "Output truncated" in format_tool_result_message(
        "read_file", ToolExecutionResult(True, "a" * 30_000)
    )


def test_project_instructions_preserve_order_case_and_byte_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "Home"
    project = tmp_path / "ExampleProject"
    child = project / "Packages" / "Editor"
    child.mkdir(parents=True)
    global_file = home / ".museai-acp" / "AGENTS.md"
    global_file.parent.mkdir(parents=True)
    global_file.write_text("Global instruction", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    (tmp_path / "AGENTS.md").write_text("Outside repository", encoding="utf-8")
    (project / ".git").write_text("gitdir: /worktree", encoding="utf-8")
    project_file = project / "AGENTS.md"
    project_file.write_text("Root instruction", encoding="utf-8")
    middle = child.parent / "CLAUDE.md"
    middle.write_text("Middle instruction", encoding="utf-8")
    leaf = child / "MUSE.md"
    leaf.write_text("葉" * 18_000 + "FILE LIMIT", encoding="utf-8")
    clip = child / "CLAUDE.md"
    clip.write_text("Total limit\n" + "界" * 18_000 + "TOTAL LIMIT", encoding="utf-8")
    try:
        (child / "AGENTS.md").symlink_to(project_file)
    except OSError:
        pass  # Windows may require developer mode for symlinks.

    text, paths = load_project_instructions(child)
    assert paths == [
        str(path.resolve()) for path in (global_file, project_file, middle, clip, leaf)
    ]
    assert (
        text.index("Global instruction")
        < text.index("Root instruction")
        < text.index("Middle instruction")
    )
    assert "ExampleProject" in text and "Outside repository" not in text
    assert "FILE LIMIT" not in text and "TOTAL LIMIT" not in text
    assert len(text.encode("utf-8")) <= 32 * 1024
    assert 0 < text.count("界") * 3 <= 16 * 1024
    assert 0 < text.count("葉") * 3 < 16 * 1024

    standalone = tmp_path / "Standalone"
    standalone.mkdir()
    assert load_project_instructions(standalone)[1] == [str(global_file.resolve())]


def test_expand_resources_and_at_files_without_reading_outside_workspace(tmp_path: Path) -> None:
    root = tmp_path / "work"
    root.mkdir()
    source = root / "Hello World.txt"
    source.write_text("project contents", encoding="utf-8")
    (root / "Other.txt").write_text("via at-file", encoding="utf-8")
    (root / "huge.txt").write_text("h" * 20_000 + "read past cap", encoding="utf-8")
    (root / "binary").write_bytes(b"\0private binary")
    (tmp_path / "secret.txt").write_text("private outside", encoding="utf-8")
    blocks = [
        s.TextContentBlock(
            text='See @"Hello World.txt" @Other.txt @../secret.txt @huge.txt @binary'
        ),
        s.ResourceContentBlock(uri=source.as_uri(), name="linked file"),
        s.ResourceContentBlock(uri=(tmp_path / "secret.txt").as_uri(), name="outside file"),
        s.ResourceContentBlock(uri="https://example.com/unfetched", name="remote"),
        s.EmbeddedResourceContentBlock(
            resource=s.TextResourceContents(uri="test://note", text="embedded note"),
        ),
    ]
    text = expand_prompt_blocks(blocks, root, SecurityPolicy(root))
    assert text.count("project contents") == 1
    assert "via at-file" in text and "embedded note" in text
    assert "[File excerpt truncated.]" in text
    assert all(
        secret not in text for secret in ("read past cap", "private outside", "private binary")
    )
    assert "https://example.com/unfetched" in text


def test_extract_prompt_attachments_handles_image_and_binary_resource() -> None:
    blocks = [
        s.TextContentBlock(type="text", text="Inspect these"),
        s.ImageContentBlock(type="image", data="iVBORw0KGgo=", mimeType="image/png"),
        s.EmbeddedResourceContentBlock(
            type="resource",
            resource=s.BlobResourceContents(
                uri="file:///tmp/spec.pdf",
                mimeType="application/pdf",
                blob="JVBERi0xLjQ=",
            ),
        ),
    ]
    attachments = extract_prompt_attachments(blocks)
    assert len(attachments) == 2
    assert attachments[0].kind == "image"
    assert attachments[0].mime_type == "image/png"
    assert attachments[0].data_b64 == "iVBORw0KGgo="
    assert attachments[1].kind == "file"
    assert attachments[1].filename == "spec.pdf"
    assert attachments[1].mime_type == "application/pdf"
    assert attachments[1].data_b64 == "JVBERi0xLjQ="


def _record(
    session_id: str,
    cwd: Path,
    *,
    thread_id: str = "tracked-thread",
    age: timedelta = timedelta(),
    scope: str = "local",
) -> AcpSessionRecord:
    time = utc_now() - age
    return AcpSessionRecord(
        session_id=session_id,
        muse_thread_id=thread_id,
        cwd=str(cwd),
        title="ACP · saved",
        created_at=time,
        updated_at=time,
        turn_count=1,
        char_count=20,
        history_preview=[HistoryTurn(user="Find notes", assistant="Found notes")],
        transport_scope=scope,
    )


def test_session_store_atomic_replacement_and_retention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = AcpSessionStore(tmp_path)
    record = _record("first", tmp_path, age=timedelta(seconds=1))
    store.save(record)
    assert store.load("first") == record
    assert store.load("../first") is None and not store.delete("../first")

    def failed_replace(source: Path, dest: Path) -> None:
        assert source.suffix == ".tmp" and dest.name == "first.json"
        assert json.loads(source.read_text(encoding="utf-8"))["turn_count"] == 2
        assert json.loads(dest.read_text(encoding="utf-8"))["turn_count"] == 1
        raise OSError("write interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(acp_context.os, "replace", failed_replace)
        with pytest.raises(OSError, match="interrupted"):
            store.save(record.model_copy(update={"turn_count": 2}))
    assert not list(store.directory.glob("*.tmp")) and store.load("first") == record

    expired = _record("stale", tmp_path, age=timedelta(days=31))
    (store.directory / "stale.json").write_text(expired.model_dump_json(), encoding="utf-8")
    assert store.load("stale") is None
    monkeypatch.setattr(acp_context, "SESSION_LIMIT", 2)
    different = tmp_path / "elsewhere"
    store.save(_record("second", different))
    store.save(_record("third", tmp_path))
    assert [entry.session_id for entry in store.list_sessions()] == ["third", "second"]
    assert [entry.session_id for entry in store.list_sessions(tmp_path)] == ["third"]
    assert store.load("first") is None and not (store.directory / "stale.json").exists()
    assert store.delete("third") and store.load("third") is None


def test_compaction_threshold_and_local_handoff() -> None:
    assert not should_compact(239_999) and should_compact(240_000)
    assert should_compact(100, 100) and not should_compact(240_000, 0)
    handoff = build_fallback_handoff(
        [HistoryTurn(user="Find notes", assistant="Found notes")],
        plan=[{"content": "Run tests", "status": "pending"}],
        modified_files=["note.txt"],
    )
    assert all(text in handoff for text in ("Find notes", "Found notes", "Run tests", "note.txt"))


async def test_local_transport_uses_mock_and_never_deletes_a_normal_chat(tmp_path: Path) -> None:
    transport = LocalMuseAcpTransport(isolated_settings(tmp_path), mock=True)
    await transport.connect()
    deltas: list[str] = []

    async def emit(text: str) -> None:
        deltas.append(text)

    try:
        assert isinstance(transport.muse, MockMuseGateway)
        ordinary = await transport.muse.create_session("ACP · ordinary chat with similar title")
        thread_id = await transport.create_thread("ACP · local")
        reply = await transport.send_prompt(thread_id, "Hello", mode="cloud_muse", on_delta=emit)
        assert reply.session_id == thread_id and "Hello" in reply.text and deltas == [reply.text]
        [thread] = await transport.list_acp_threads()
        assert thread.title == "ACP · local" and thread.turn_count == 1
        assert not await transport.delete_thread(ordinary.session_id)
        with pytest.raises(MuseGatewayError, match="not found"):
            await transport.send_prompt(ordinary.session_id, "Unexpected")
        assert await transport.delete_thread(thread_id)
        assert not await transport.list_acp_threads()
        assert ordinary.session_id in {
            item.session_id for item in await transport.muse.list_sessions()
        }
    finally:
        await transport.close()


async def test_local_transport_reads_sqlite_proxy_policy(tmp_path: Path) -> None:
    settings = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, PROXY_ONLY=True)
    settings.ensure_dirs()
    store = StateStore(settings.db_path)
    await store.initialize()
    try:
        await store.set_kv(
            PROXY_KV_KEY,
            ProxyConfig(
                enabled=True, proxy_only=True, default_proxy="http://127.0.0.1:7890"
            ).model_dump_json(),
        )
    finally:
        await store.close()

    transport = LocalMuseAcpTransport(settings, mock=True)
    await transport.connect()
    try:
        assert transport.proxy_manager.source == "runtime"
        assert transport.proxy_manager.proxy_only
        assert (
            transport.proxy_manager.resolve("muse", target_url="https://muse.ai/")
            == "http://127.0.0.1:7890"
        )
    finally:
        await transport.close()


class TelegramStub(ChannelAdapter):
    channel_type = ChannelType.TELEGRAM

    def __init__(self) -> None:
        super().__init__()
        self.connected = False
        self.syncs = 0

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    async def send(self, message: Any) -> str | None:
        return None

    def status(self) -> ChannelStatus:
        return ChannelStatus(channel=self.channel_type, enabled=True, connected=self.connected)

    async def sync_commands(self) -> dict[str, Any]:
        self.syncs += 1
        return {
            "ok": True,
            "synced": True,
            "detail": "已同步管理员与默认命令菜单",
            "scopes": ["default", "group", "admin:12345"],
        }


def test_admin_rest_acp_lifecycle_and_telegram_sync(tmp_path: Path) -> None:
    settings = isolated_settings(tmp_path)
    app = main.build_runtime(settings)
    ctx = app.state.context
    with TestClient(app) as client:
        assert client.get("/api/acp/status", params={"token": TOKEN}).status_code == 401
        for method, path in (
            ("POST", "/api/acp/sessions"),
            ("POST", "/api/acp/sessions/test/prompt"),
            ("DELETE", "/api/acp/sessions/test"),
            ("POST", "/api/acp/cleanup"),
            ("POST", "/api/channels/telegram/sync-commands"),
        ):
            assert client.request(method, path, json={}).status_code == 401

        response = client.get("/api/acp/status", headers=HEADERS)
        assert response.json() == {
            "enabled": True,
            "default_mode": "local_coding",
            "approval_mode": "ask",
            "allow_outside_cwd": False,
            "persist_sessions": True,
            "warm_pool_size": 0,
            "compact_threshold_chars": 240_000,
            "gateway_authenticated": True,
            "mock_mode": True,
            "active_remote_threads": [],
            "local_cli_command": "muse-connect acp",
            "remote_bridge_endpoint": "/api/acp",
        }

        normal = client.post("/api/chats", headers=HEADERS, json={"title": "Ordinary"}).json()[
            "session"
        ]
        normal_id = normal["session_id"]
        path = f"/api/acp/sessions/{normal_id}"
        adopted = client.post(f"{path}/prompt", headers=HEADERS, json={"text": "Hi"})
        assert adopted.status_code == 200 and ctx.acp_threads[normal_id].turn_count == 1
        assert client.delete(path, headers=HEADERS).json() == {"ok": True, "session_id": normal_id}

        def create(title: str) -> dict[str, Any]:
            response = client.post("/api/acp/sessions", headers=HEADERS, json={"title": title})
            assert response.status_code == 200, response.text
            return response.json()["session"]

        created = create("ACP · editor")
        sid = created["session_id"]
        assert set(created) == {"session_id", "title", "created_at", "last_used_at", "turn_count"}
        assert created["turn_count"] == 0 and created["title"] == "ACP · editor"
        path = f"/api/acp/sessions/{sid}"
        assert client.post(f"{path}/prompt", headers=HEADERS, json={"text": " "}).status_code == 400
        prompt = client.post(
            f"{path}/prompt", headers=HEADERS, json={"text": "Hello", "mode": "cloud_muse"}
        )
        assert prompt.status_code == 200 and "Hello" in prompt.json()["reply"]["text"]
        tracked = client.get("/api/acp/status", headers=HEADERS).json()["active_remote_threads"]
        assert (
            tracked[0]["turn_count"] == 1 and tracked[0]["last_used_at"] >= created["last_used_at"]
        )
        assert client.delete(path, headers=HEADERS).json() == {"ok": True, "session_id": sid}

        stale = create("Idle")
        ctx.acp_threads[stale["session_id"]].last_used_at -= timedelta(minutes=11)
        active = create("Recent")
        assert client.post("/api/acp/cleanup", headers=HEADERS).json() == {"ok": True, "removed": 1}
        threads = client.get("/api/acp/status", headers=HEADERS).json()["active_remote_threads"]
        assert [item["session_id"] for item in threads] == [active["session_id"]]
        assert client.post("/api/acp/cleanup", headers=HEADERS, json={"all": True}).json() == {
            "ok": True,
            "removed": 1,
        }
        sessions = client.get("/api/chats", headers=HEADERS).json()["sessions"]
        assert normal_id in {item["session_id"] for item in sessions}
        assert sid not in {item["session_id"] for item in sessions}

        route = "/api/channels/telegram/sync-commands"
        for adapter in (None, TelegramStub()):
            if adapter is not None:
                ctx.channels.register(adapter)
            response = client.post(route, headers=HEADERS)
            assert response.status_code == 400
            assert response.json() == {"detail": "Telegram 渠道未启用或未连接。"}
        adapter.connected = True
        assert client.post(route, headers=HEADERS).json() == {
            "ok": True,
            "synced": True,
            "detail": "已同步管理员与默认命令菜单",
            "scopes": ["default", "group", "admin:12345"],
        }
        assert adapter.syncs == 1


def test_acp_rest_disable_auth_and_proxy_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated_settings(tmp_path, ACP_ENABLED=False)
    app = main.build_runtime(settings)
    ctx = app.state.context
    path = "/api/acp/sessions"
    with TestClient(app) as client:
        assert client.get("/api/acp/status", headers=HEADERS).json()["enabled"] is False
        assert client.post(path, headers=HEADERS, json={"title": "disabled"}).status_code == 400
        settings.acp_enabled = True
        for error, code in (
            (MuseAuthError("secret"), 503),
            (ProxyRequiredError("Proxy required"), 502),
        ):
            monkeypatch.setattr(ctx.muse, "create_session", AsyncMock(side_effect=error))
            response = client.post(path, headers=HEADERS, json={"title": "error"})
            assert response.status_code == code and "secret" not in response.text


def test_runtime_wires_telegram_reactions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from muse_connect.channels import telegram

    adapter = TelegramStub()
    monkeypatch.setattr(telegram, "TelegramAdapter", lambda settings, *, proxy_manager: adapter)
    app = main.build_runtime(isolated_settings(tmp_path, TELEGRAM_ENABLED=True))
    ctx = app.state.context
    assert ctx.channels.get(ChannelType.TELEGRAM) is adapter
    assert adapter._reaction_handler == ctx.router.handle_reaction


def test_bridge_rehydrates_only_previously_registered_threads(tmp_path: Path) -> None:
    settings = isolated_settings(tmp_path)
    ctx = main.build_runtime(settings).state.context
    # Exercise the durable bridge path using an isolated gateway; no live account.
    settings.muse_connect_mock = False
    with TestClient(create_app(ctx)) as first:
        created = first.post("/api/acp/sessions", headers=HEADERS, json={"title": "Keep"})
        sid = created.json()["session"]["session_id"]
    ctx.acp_threads.clear()
    with TestClient(create_app(ctx)) as restarted:
        response = restarted.post(
            f"/api/acp/sessions/{sid}/prompt", headers=HEADERS, json={"text": "Continue"}
        )
        assert response.status_code == 200
        assert ctx.acp_threads[sid].turn_count == 1


async def test_remote_transport_against_fastapi(tmp_path: Path) -> None:
    app = main.build_runtime(isolated_settings(tmp_path))
    remote = RemoteBridgeAcpTransport(
        "http://testserver", TOKEN, http_transport=httpx.ASGITransport(app=app)
    )
    rejected = RemoteBridgeAcpTransport(
        "http://testserver", "wrong", http_transport=httpx.ASGITransport(app=app)
    )
    deltas: list[str] = []

    async def emit(text: str) -> None:
        deltas.append(text)

    async with app.router.lifespan_context(app):
        await remote.connect()
        await rejected.connect()
        try:
            with pytest.raises(MuseAuthError, match="ADMIN_TOKEN"):
                await rejected.list_acp_threads()
            sid = await remote.create_thread("ACP · remote")
            reply = await remote.send_prompt(sid, "Bridge test", mode="cloud_muse", on_delta=emit)
            assert (
                "Bridge test" in reply.text and reply.session_id == sid and deltas == [reply.text]
            )
            [tracked] = await remote.list_acp_threads()
            assert tracked.session_id == sid and tracked.turn_count == 1
            assert await remote.delete_thread(sid)
            assert await remote.list_acp_threads() == []
        finally:
            await remote.close()
            await rejected.close()


class RecordingClient:
    def __init__(self, *decisions: str) -> None:
        self.updates: list[tuple[str, Any]] = []
        self.permissions: list[tuple[s.ToolCallUpdate, list[s.PermissionOption]]] = []
        self.decisions = deque(decisions)

    async def session_update(self, session_id: str, update: Any) -> None:
        self.updates.append((session_id, update))

    async def request_permission(
        self,
        session_id: str,
        tool_call: s.ToolCallUpdate,
        options: list[s.PermissionOption],
    ) -> s.RequestPermissionResponse:
        self.permissions.append((tool_call, options))
        if not self.decisions:
            raise acp.RequestError.method_not_found("session/request_permission")
        return s.RequestPermissionResponse(
            outcome=s.AllowedOutcome(option_id=self.decisions.popleft())
        )

    @property
    def text(self) -> str:
        return "".join(
            update.content.text
            for _, update in self.updates
            if isinstance(update, s.AgentMessageChunk)
        )


class ScriptedTransport(AcpMuseTransport):
    def __init__(
        self,
        *replies: str | list[str] | Exception | Callable[[], Awaitable[str]],
    ) -> None:
        self.replies = deque(replies)
        self.created: list[str] = []
        self.tracked: dict[str, AcpRemoteThread] = {}
        self.sent: list[tuple[str, str, str]] = []
        self.deleted: list[str] = []

    async def connect(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def create_thread(self, title: str) -> str:
        sid = f"thread-{len(self.created) + 1}"
        self.created.append(sid)
        self.tracked[sid] = AcpRemoteThread(session_id=sid, title=title)
        return sid

    async def send_prompt(
        self,
        thread_id: str,
        text: str,
        *,
        mode: str = "local_coding",
        on_delta: DeltaCallback | None = None,
    ) -> MuseReply:
        assert thread_id in self.tracked
        self.sent.append((thread_id, text, mode))
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = await reply()
        chunks = [reply] if isinstance(reply, str) else reply
        if on_delta is not None:
            for chunk in chunks:
                await on_delta(chunk)
        return MuseReply(session_id=thread_id, text="".join(chunks))

    async def delete_thread(self, thread_id: str) -> bool:
        self.deleted.append(thread_id)
        return self.tracked.pop(thread_id, None) is not None

    async def list_acp_threads(self) -> list[AcpRemoteThread]:
        return list(self.tracked.values())


@asynccontextmanager
async def active_agent(
    settings: Settings,
    transport: AcpMuseTransport,
    client: RecordingClient,
) -> AsyncIterator[server.MuseAcpAgent]:
    agent = server.MuseAcpAgent(settings, transport)
    agent.on_connect(client)
    await transport.connect()
    try:
        yield agent
    finally:
        await agent.close()
        await transport.close()


async def ask(agent: server.MuseAcpAgent, sid: str, text: str) -> s.PromptResponse:
    return await agent.prompt(session_id=sid, prompt=[s.TextContentBlock(text=text)])


def tag(name: str, args: dict[str, Any]) -> str:
    return f'<muse_tool name="{name}">{json.dumps(args)}</muse_tool>'


async def test_warm_pool_cleanup_only_targets_owned_orphans(tmp_path: Path) -> None:
    transport = ScriptedTransport()
    registry = AcpThreadRegistry(tmp_path)
    store = AcpSessionStore(tmp_path)
    pool = WarmThreadPool(transport, registry, size=1, session_store=store)
    pool.start()
    await pool._fill_task
    assert await pool.acquire("Project") == transport.created[0]
    await pool._fill_task
    thread = transport.created[0]
    pool.release(thread)
    keep = await transport.create_thread("Save this")
    idle = await transport.create_thread("Orphaned")
    unrelated = await transport.create_thread("ACP · normal conversation")
    for sid in (keep, idle):
        registry.put(
            AcpRemoteThread(session_id=sid, last_used_at=utc_now() - timedelta(minutes=20))
        )
    store.save(_record("resume", tmp_path, thread_id=keep))
    try:
        assert await pool.cleanup_threads(dry_run=True) == 1 and not transport.deleted
        assert await pool.cleanup_threads() == 1 and transport.deleted == [idle]
        assert unrelated in transport.tracked and keep in transport.tracked
        assert await pool.cleanup_threads(all_threads=True) == 2
        assert unrelated in transport.tracked and keep not in transport.tracked
    finally:
        await pool.close()


async def test_agent_modes_commands_persist_and_resume(tmp_path: Path) -> None:
    transport = ScriptedTransport(["云端", "回复"], "继续")
    client = RecordingClient()
    settings = isolated_settings(tmp_path)
    async with active_agent(settings, transport, client) as agent:
        initialized = await agent.initialize(1)
        assert initialized.protocol_version == acp.PROTOCOL_VERSION == 1
        assert initialized.agent_info == s.Implementation(
            name="muse-connect",
            title="MuseConnect ACP",
            version=__version__,
        )
        caps = initialized.agent_capabilities
        assert caps.load_session and caps.session_capabilities.list is not None
        assert (
            caps.prompt_capabilities.embedded_context
            and caps.mcp_capabilities.http
            and caps.mcp_capabilities.sse
        )
        created = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        sid = created.session_id
        assert created.modes.current_mode_id == "local_coding"
        assert {item.id for item in created.modes.available_modes} == {"local_coding", "cloud_muse"}
        [commands] = [
            update for _, update in client.updates if isinstance(update, s.AvailableCommandsUpdate)
        ]
        assert {command.name for command in commands.available_commands} == {
            "status",
            "mode",
            "compact",
            "clear",
            "memory",
            "sessions",
            "shells",
            "clear-pool",
            "help",
        }
        for command in ("/status", "/help", "/mode", "/memory", "/sessions", "/shells"):
            assert (await ask(agent, sid, command)).stop_reason == "end_turn"
        assert "Mode: local_coding" in client.text and "/compact" in client.text
        assert not transport.sent
        assert isinstance(await agent.set_session_mode(sid, "cloud_muse"), s.SetSessionModeResponse)
        await ask(agent, sid, "/mode invalid")
        assert "Usage: /mode" in client.text
        reply = await ask(agent, sid, "  直接传给 Muse  ")
        assert reply.stop_reason == "end_turn" and "云端回复" in client.text
        assert transport.sent == [("thread-1", "  直接传给 Muse  ", "cloud_muse")]
        [listed] = (await agent.list_sessions(cwd=str(tmp_path))).sessions
        assert listed.session_id == sid and listed.cwd == str(tmp_path.resolve())
        assert not (await agent.list_sessions(cwd=str(tmp_path / "other"))).sessions

    after_restart = RecordingClient()
    async with active_agent(settings, transport, after_restart) as restored:
        loaded = await restored.load_session(str(tmp_path), sid)
        assert loaded.modes.current_mode_id == "cloud_muse" and "云端回复" in after_restart.text
        assert (await ask(restored, sid, "再问一句")).stop_reason == "end_turn"
        assert transport.sent[-1] == ("thread-1", "再问一句", "cloud_muse")
        await ask(restored, sid, "/mode local_coding")
        assert restored.sessions[sid].record.mode == "local_coding"
        assert restored.sessions[sid].record.muse_thread_id == "thread-2"
        await ask(restored, sid, "/clear")
        record = restored.store.load(sid)
        assert (
            record.muse_thread_id == "thread-3"
            and record.turn_count == 0
            and not record.history_preview
        )
        assert "Started a fresh Muse thread" in after_restart.text
        other = tmp_path / "other"
        other.mkdir()
        with pytest.raises(acp.RequestError, match="Invalid params"):
            await restored.load_session(str(other), sid)


async def test_tool_roundtrip_plan_probe_completed_diff_and_permission(tmp_path: Path) -> None:
    source = tmp_path / "note.txt"
    source.write_text("before", encoding="utf-8")
    plan = tag("update_plan", {"steps": [{"content": "Edit note", "status": "in_progress"}]})
    read = tag("read_file", {"path": "note.txt"})
    edit = tag("edit_file", {"path": "note.txt", "old_text": "before", "new_text": "middle"})
    edit_again = tag("edit_file", {"path": "note.txt", "old_text": "middle", "new_text": "after"})
    finish = tag("update_plan", {"steps": [{"content": "Edit note", "status": "completed"}]})
    finish += tag("task_done", {"summary": "Updated the note", "modified_files": ["note.txt"]})
    transport = ScriptedTransport(
        ["Reading. <muse_", plan[6:] + read], edit, edit_again, "One moment.", finish
    )
    client = RecordingClient("allow_always")
    async with active_agent(isolated_settings(tmp_path), transport, client) as agent:
        sid = (await agent.new_session(str(tmp_path))).session_id
        assert (await ask(agent, sid, "Improve the note")).stop_reason == "end_turn"
        assert source.read_text(encoding="utf-8") == "after"
        assert "Improve the note" in transport.sent[0][1] and "local_coding" in transport.sent[0][1]
        assert "[OK] read_file" in transport.sent[1][1] and "1: before" in transport.sent[1][1]
        assert "[OK] edit_file" in transport.sent[2][1]
        assert "unfinished steps" in transport.sent[4][1]
        assert (
            "<muse_" not in client.text
            and "Reading." in client.text
            and "Updated the note" in client.text
        )
        [first, last] = [
            update for _, update in client.updates if isinstance(update, s.AgentPlanUpdate)
        ]
        assert first.entries[0].status == "in_progress" and last.entries[0].status == "completed"
        [permission] = client.permissions
        assert {item.kind for item in permission[1]} == {
            "allow_once",
            "allow_always",
            "reject_once",
            "reject_always",
        }
        assert "-before" in permission[0].content[0].content.text
        updates = [update for _, update in client.updates if isinstance(update, s.ToolCallProgress)]
        assert [update.status for update in updates] == ["completed"] * 3
        [diff] = [
            item for item in updates[-1].content if isinstance(item, s.FileEditToolCallContent)
        ]
        assert Path(diff.path) == source and diff.old_text == "middle" and diff.new_text == "after"


@pytest.mark.parametrize(
    "approval,decision", [("read_only", ""), ("ask", ""), ("ask", "reject_once")]
)
async def test_denied_tool_feedback_never_applies_write(
    tmp_path: Path, approval: str, decision: str
) -> None:
    transport = ScriptedTransport(
        tag("write_file", {"path": "blocked.txt", "content": "blocked"}), "Understood."
    )
    client = RecordingClient(*([decision] if decision else []))
    settings = isolated_settings(tmp_path, ACP_APPROVAL_MODE=approval)
    async with active_agent(settings, transport, client) as agent:
        sid = (await agent.new_session(str(tmp_path))).session_id
        assert (await ask(agent, sid, "Attempt a write")).stop_reason == "end_turn"
    assert not (tmp_path / "blocked.txt").exists()
    assert "[ERROR] write_file" in transport.sent[1][1]
    assert len(client.permissions) == int(approval == "ask")
    assert any(
        isinstance(update, s.ToolCallProgress) and update.status == "failed"
        for _, update in client.updates
    )


async def test_mcp_tool_discovery_and_call_through_agent(tmp_path: Path) -> None:
    name = "mcp__fixture__lookup"
    command = (
        "from mcp.server.fastmcp import FastMCP\n"
        "from mcp.types import ToolAnnotations\n"
        "mcp = FastMCP('Fixture')\n"
        "@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))\n"
        "def lookup(term: str) -> str:\n"
        "    return 'Lookup: ' + term\n"
        "mcp.run()\n"
    )
    config = s.McpServerStdio(name="fixture", command=sys.executable, args=["-c", command], env=[])
    scripted = ScriptedTransport(tag(name, {"term": "Muse"}), "Finished.")
    client = RecordingClient()
    settings = isolated_settings(tmp_path, ACP_APPROVAL_MODE="read_only")
    async with active_agent(settings, scripted, client) as agent:
        sid = (await agent.new_session(str(tmp_path), mcp_servers=[config])).session_id
        assert (await ask(agent, sid, "Look it up")).stop_reason == "end_turn"
        assert name in scripted.sent[0][1], agent.sessions[sid].mcp.status_summary()
        assert "[OK] " + name in scripted.sent[1][1] and "Lookup: Muse" in scripted.sent[1][1]
        assert not client.permissions


async def test_agent_cancel_stops_inflight_turn_and_next_turn_works(tmp_path: Path) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def blocked() -> str:
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    transport = ScriptedTransport(blocked, "new reply")
    client = RecordingClient()
    async with active_agent(isolated_settings(tmp_path), transport, client) as agent:
        sid = (await agent.new_session(str(tmp_path))).session_id
        active = asyncio.create_task(ask(agent, sid, "wait"))
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(acp.RequestError, match="Invalid request"):
            await agent.set_session_mode(sid, "cloud_muse")
        await agent.cancel(sid)
        await agent.cancel(sid)
        assert (await asyncio.wait_for(active, timeout=2)).stop_reason == "cancelled"
        assert stopped.is_set()
        assert (await ask(agent, sid, "retry")).stop_reason == "end_turn"
        assert "new reply" in client.text


async def test_streaming_tool_tag_is_hidden_before_the_reply_settles(tmp_path: Path) -> None:
    pause = asyncio.Event()
    resume = asyncio.Event()
    target = tmp_path / "note.txt"
    target.write_text("old", encoding="utf-8")
    tool = tag("edit_file", {"path": "note.txt", "old_text": "old", "new_text": "new"})

    class StreamingTransport(ScriptedTransport):
        async def send_prompt(
            self,
            thread_id: str,
            text: str,
            *,
            mode: str = "local_coding",
            on_delta: DeltaCallback | None = None,
        ) -> MuseReply:
            if not pause.is_set():
                assert on_delta is not None
                await on_delta("Working. " + tool[:8])
                pause.set()
                await resume.wait()
                await on_delta(tool[8:])
                return MuseReply(session_id=thread_id, text="Working. " + tool)
            return await super().send_prompt(thread_id, text, mode=mode, on_delta=on_delta)

    client = RecordingClient("allow_once")
    async with active_agent(
        isolated_settings(tmp_path), StreamingTransport("Done."), client
    ) as agent:
        sid = (await agent.new_session(str(tmp_path))).session_id
        pending = asyncio.create_task(ask(agent, sid, "Edit the note."))
        try:
            await asyncio.wait_for(pause.wait(), timeout=2)
            assert client.text == "Working. "
            assert not client.permissions and target.read_text(encoding="utf-8") == "old"
        finally:
            resume.set()
            assert (await asyncio.wait_for(pending, timeout=2)).stop_reason == "end_turn"
        assert target.read_text(encoding="utf-8") == "new" and "<muse_tool" not in client.text


@pytest.mark.parametrize("summary_ok", [True, False])
async def test_auto_compaction_seeds_new_thread_and_reinjects_context(
    tmp_path: Path,
    summary_ok: bool,
) -> None:
    (tmp_path / "AGENTS.md").write_text("Always verify note behavior.", encoding="utf-8")
    summary = "Verified handoff" if summary_ok else MuseGatewayError("summary request failed")
    transport = ScriptedTransport(
        "First reply", summary, "ACK", "Next reply", "manual summary", "ACK"
    )
    client = RecordingClient()
    settings = isolated_settings(
        tmp_path, ACP_COMPACT_THRESHOLD_CHARS=1, ACP_PROJECT_INSTRUCTIONS=True
    )
    async with active_agent(settings, transport, client) as agent:
        sid = (await agent.new_session(str(tmp_path))).session_id
        assert (await ask(agent, sid, "First task")).stop_reason == "end_turn"
        assert transport.sent[0][0] == transport.sent[1][0] == "thread-1"
        assert "Goal and constraints" in transport.sent[1][1]
        assert transport.sent[2][0] == "thread-2" and transport.sent[2][2] == "cloud_muse"
        assert ("Verified handoff" if summary_ok else "First task") in transport.sent[2][1]
        assert agent.store.load(sid).muse_thread_id == "thread-2"
        settings.acp_compact_threshold_chars = 0
        await ask(agent, sid, "Next task")
        assert "Always verify note behavior." in transport.sent[3][1]
        await ask(agent, sid, "/compact")
        assert transport.sent[-1][0] == "thread-3" and "manual summary" in transport.sent[-1][1]


@pytest.mark.parametrize("command", ["print-codeg-config", "print-zed-config"])
def test_cli_config_generators_local_and_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    monkeypatch.setenv("MUSE_CONNECT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ACP_REMOTE_TOKEN", "do-not-print")

    def output(*options: str) -> tuple[dict[str, Any], dict[str, Any]]:
        monkeypatch.setattr(sys, "argv", ["muse-connect", command, *options])
        assert main.cli() == 0
        raw = capsys.readouterr().out
        assert "do-not-print" not in raw
        result = json.loads(raw)
        if command == "print-zed-config":
            spec = result["agent_servers"]["muse-connect"]
            assert spec["type"] == "custom" and Path(spec["command"]).stem == "muse-connect"
        else:
            spec = result["distribution"]["uvx"]
            assert result["id"] == spec["cmd"] == "muse-connect"
            assert (Path(spec["package"]) / "pyproject.toml").is_file()
        return result, spec

    _, local = output("--mock")
    assert local["args"] == ["acp", "--mode", "local_coding", "--approval", "ask", "--mock"]
    assert local["env"] == {"MUSE_CONNECT_DATA_DIR": str(tmp_path / "data"), "ACP_REMOTE_URL": ""}
    _, remote = output(
        "--remote", "http://localhost:8080", "--mode", "cloud_muse", "--approval", "read_only"
    )
    assert remote["args"] == [
        "acp",
        "--mode",
        "cloud_muse",
        "--approval",
        "read_only",
        "--remote",
        "http://localhost:8080",
    ]
    assert remote["env"]["ACP_REMOTE_TOKEN"] == "<YOUR_ADMIN_TOKEN>"


def test_cli_uses_configured_remote_and_cleanup_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = isolated_settings(
        tmp_path, ACP_REMOTE_URL="http://localhost:8080", ACP_REMOTE_TOKEN=TOKEN
    )
    monkeypatch.setattr(main, "Settings", lambda: settings)
    stdio = AsyncMock(return_value=0)
    cleanup = AsyncMock(return_value=2)
    monkeypatch.setattr(server, "run_acp_stdio", stdio)
    monkeypatch.setattr(server, "cleanup_acp_threads", cleanup)
    monkeypatch.setattr(sys, "argv", ["muse-connect", "acp", "--mode", "cloud_muse"])
    assert main.cli() == 0
    stdio.assert_awaited_once_with(
        settings,
        remote_url="http://localhost:8080",
        remote_token=TOKEN,
        mock=False,
        mode="cloud_muse",
        approval=None,
    )
    monkeypatch.setattr(sys, "argv", ["muse-connect", "acp-cleanup", "--dry-run", "--all"])
    assert main.cli() == 0 and "2" in capsys.readouterr().out
    cleanup.assert_awaited_once_with(settings, dry_run=True, all_threads=True)


async def test_acp_stdio_frames_and_command_advertisement_order(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "muse_connect.main",
        "acp",
        "--mock",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={
            **os.environ,
            "MUSE_CONNECT_DATA_DIR": str(tmp_path / "data"),
            "ACP_REMOTE_URL": "",
            "ACP_ENABLED": "true",
            "ACP_PERSIST_SESSIONS": "true",
            "ACP_PROJECT_INSTRUCTIONS": "false",
            "ACP_WARM_POOL_SIZE": "1",
            "MUSE_CONNECT_LOG_LEVEL": "DEBUG",
        },
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None

    async def send(request_id: int, method: str, params: dict[str, Any]) -> None:
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        await process.stdin.drain()

    async def read() -> dict[str, Any]:
        line = await asyncio.wait_for(process.stdout.readline(), timeout=15)
        if not line:
            stderr = await process.stderr.read()
            pytest.fail(f"ACP process closed early: {stderr.decode(errors='replace')}")
        data = json.loads(line)
        assert data["jsonrpc"] == "2.0"
        return data

    try:
        await send(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        init = await read()
        assert (
            init["id"] == 1
            and init["result"]["agentCapabilities"]["sessionCapabilities"]["list"] == {}
        )
        await send(2, "session/new", {"cwd": str(tmp_path), "mcpServers": []})
        created = await read()
        assert created["id"] == 2
        sid = created["result"]["sessionId"]
        commands = await read()
        assert commands["params"]["sessionId"] == sid
        assert commands["params"]["update"]["sessionUpdate"] == "available_commands_update"
        await send(
            3, "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "/status"}]}
        )
        message = (await read())["params"]["update"]
        assert (
            message["sessionUpdate"] == "agent_message_chunk"
            and "Mode:" in message["content"]["text"]
        )
        assert (await read())["result"]["stopReason"] == "end_turn"
        await send(4, "session/list", {"cwd": str(tmp_path)})
        assert (await read())["result"]["sessions"][0]["sessionId"] == sid
        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), timeout=15) == 0
        assert not await process.stdout.read()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
