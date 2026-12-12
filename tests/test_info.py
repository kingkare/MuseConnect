"""Acceptance coverage for the v0.2 SDK, IM, and REST information queries."""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect import __version__, main
from muse_connect.channels.base import ChannelRegistry
from muse_connect.core import router as router_module
from muse_connect.core.router import MessageRouter
from muse_connect.models import (
    AttachmentKind,
    ChannelType,
    ChatScope,
    MuseFileInfo,
    MuseOverviewInfo,
    SessionBinding,
)
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.muse.gateway import MuseGateway
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.store import StateStore
from muse_connect.web import app as web_module
from muse_connect.web.app import AppContext
from tests.test_muse import AT_MS, chat_event
from tests.test_muse import settings as settings
from tests.test_muse import wire as wire
from tests.test_router import FakeChannel, inbound, isolated_settings

_STARTED = datetime(2026, 12, 8, tzinfo=UTC)
_LOCAL_AT = datetime.fromtimestamp(AT_MS / 1000).strftime("%Y-%m-%d %H:%M")
_TOKEN = "info-test-token"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_MAIL_UNAVAILABLE = "当前 Muse 账号未开通 Muse Mail。"


@pytest.fixture
async def query_gateway(settings, wire) -> AsyncIterator[MuseGateway]:
    gateway = MuseGateway(settings)
    try:
        yield gateway
    finally:
        await gateway.close()


@pytest.mark.parametrize(
    ("unread", "expected"),
    [
        (3, 3),
        ({"unread_count": 4, "thread_id": "main"}, 4),
        ({"count": 5}, 5),
        ({"unread": 6}, 6),
        ({"unread_count": 0, "count": 99}, 0),
        ({"unread_count": None}, 0),
    ],
)
async def test_gateway_overview_uses_sdk_counts_and_refreshes_missing_identity(
    query_gateway, wire, unread, expected
):
    wire.responses["identity"] = {}
    assert (await query_gateway.connect()).identity == ""
    wire.responses.update(
        {
            "sessions.list": {
                "sessions": [
                    {"session_id": "native-main", "is_primary": True},
                    {"session_id": "side-a", "is_thread": True},
                ]
            },
            "chat.unread_count": unread,
            "identity": {"email": "owner@example.com", "name": "Muse"},
            "voice.active_voice": {"active_voice": {"name": "Calm"}},
            "egress.approvals": {
                "pending_approvals": [
                    {"approval_id": "pending-1", "status": "pending"},
                    {"approval_id": "done-1", "status": "approved"},
                ]
            },
        }
    )
    wire.call_json.reset_mock()
    assert (await query_gateway.get_overview_info()).model_dump() == {
        "vm_id": "vm-unit-test",
        "identity": "owner@example.com",
        "session_count": 2,
        "unread_count": expected,
        "pending_approvals_count": 1,
        "active_voice": "Calm",
    }
    assert wire.call_json.call_args_list == [
        call("sessions.list"),
        call("chat.unread_count"),
        call("identity", timeout=5),
        call("voice.active_voice", timeout=5),
        call("egress.approvals", body={}, timeout=5),
    ]
    assert (await query_gateway.get_status()).identity == "owner@example.com"


async def test_gateway_overview_tolerates_optional_voice_and_approval_failures(query_gateway, wire):
    wire.responses["chat.unread_count"] = 7

    def respond(method, **kwargs):
        if method == "voice.active_voice":
            raise sdk.GatewayError(401, "voice unavailable")
        if method == "egress.approvals":
            raise sdk.GatewayError(502, "sentinel not responding")
        return wire.respond(method, **kwargs)

    await query_gateway.connect()
    wire.call_json.reset_mock()
    wire.call_json.side_effect = respond
    info = await query_gateway.get_overview_info()
    assert (info.identity, info.unread_count, info.active_voice, info.pending_approvals_count) == (
        "Muse Tester", 7, "", 0
    )
    assert "identity" not in [rpc.args[0] for rpc in wire.call_json.call_args_list]
    assert (await query_gateway.get_status()).authenticated
    wire.close.assert_not_called()


async def test_gateway_overview_propagates_approval_auth_failure(query_gateway, wire, monkeypatch):
    wire.responses.update({"chat.unread_count": 1, "voice.active_voice": "Calm"})
    monkeypatch.setattr(
        query_gateway, "list_pending_approvals", AsyncMock(side_effect=MuseAuthError("expired"))
    )
    with pytest.raises(MuseAuthError):
        await query_gateway.get_overview_info()


async def test_gateway_tasks_and_goals_map_sdk_rows(query_gateway, wire):
    wire.responses.update(
        {
            "tasks.list": {
                "schedules": [
                    {
                        "id": "brief",
                        "title": "早报",
                        "enabled": True,
                        "pausable": True,
                        "schedule_key": "daily@08:30:00",
                        "next_run_at_utc": AT_MS // 1000,
                        "last_run": {"status": "succeeded"},
                    },
                    {
                        "id": "weekly",
                        "title": "周报",
                        "enabled": False,
                        "pausable": True,
                        "schedule_key": "weekly@fri@18:00:00",
                    },
                    {"id": "one-off", "title": "一次提醒", "enabled": False, "pausable": False},
                ]
            },
            "goals.list": {
                "goals": [
                    {"goal_id": "release", "title": "发布", "status": "active", "summary": "联调中"},
                    {"id": "review", "title": "复盘", "status": "completed", "subtitle": "已归档"},
                ]
            },
        }
    )
    first, paused, disabled = await query_gateway.list_tasks()
    assert first.model_dump() == {
        "task_id": "brief", "title": "早报", "enabled": True, "paused": False,
        "schedule": "daily@08:30:00", "next_run_at": _LOCAL_AT, "last_status": "succeeded",
    }
    assert not paused.enabled and paused.paused and paused.next_run_at == ""
    assert not disabled.enabled and not disabled.paused
    assert [goal.model_dump() for goal in await query_gateway.list_goals()] == [
        {"goal_id": "release", "title": "发布", "status": "active", "summary": "联调中"},
        {"goal_id": "review", "title": "复盘", "status": "completed", "summary": "已归档"},
    ]
    assert wire.call_json.call_args_list[-2:] == [call("tasks.list"), call("goals.list")]


async def test_gateway_mail_maps_threads_and_uses_sdk_cursor_only_as_needed(query_gateway, wire):
    wire.responses["email.mailbox.get"] = {"address": "muse@example.com", "enabled": True}
    first = {
        "id": "thread-1",
        "subject": "发布审阅",
        "last_message": {
            "header_from": "team@example.com",
            "preview": "请核对版本号。",
            "created_at": AT_MS // 1000,
        },
        "unread_count": 1,
    }

    def respond(method, *, body=None, **kwargs):
        if method == "email.threads.list":
            if body == {}:
                return {"data": [first], "paging": {"cursors": {"after": "next-page"}}}
            assert body == {"cursor": "next-page"}
            return {"data": [{"id": "thread-2", "subject": "议程"}, {"id": "beyond-limit"}]}
        return wire.respond(method, body=body, **kwargs)

    wire.call_json.side_effect = respond
    mail = await query_gateway.get_mail_info(limit=2)
    assert mail.model_dump() == {
        "available": True,
        "address": "muse@example.com",
        "note": "",
        "threads": [
            {
                "thread_id": "thread-1", "subject": "发布审阅", "sender": "team@example.com",
                "snippet": "请核对版本号。", "updated_at": _LOCAL_AT, "unread": True,
            },
            {
                "thread_id": "thread-2", "subject": "议程", "sender": "", "snippet": "",
                "updated_at": "", "unread": False,
            },
        ],
    }
    assert wire.call_json.call_args_list[1:] == [
        call("email.mailbox.get"),
        call("email.threads.list", body={}),
        call("email.threads.list", body={"cursor": "next-page"}),
    ]
    wire.call_json.reset_mock()
    assert len((await query_gateway.get_mail_info(limit=1)).threads) == 1
    assert wire.call_json.call_args_list == [
        call("email.mailbox.get"), call("email.threads.list", body={})
    ]


@pytest.mark.parametrize("method", ["email.mailbox.get", "email.threads.list"])
@pytest.mark.parametrize(
    ("status", "body", "probe_chat"),
    [
        (404, "not found", False),
        (-1, "api error: {'code': 'email_not_enabled'}", False),
        (502, '{"error":{"code":"email_upstream_rejected"}}', False),
        (400, '{"type":"emailMailboxNotFound"}', False),
        (403, "forbidden", True),
        (501, "not implemented", True),
    ],
)
async def test_gateway_mail_unavailability_preserves_the_live_socket(
    query_gateway, wire, method, status, body, probe_chat
):
    before = await query_gateway.connect()
    wire.responses.update(
        {"email.mailbox.get": {"address": "owner@example.com"}, "chat.unread_count": 2}
    )

    def respond(rpc, **kwargs):
        if rpc == method:
            raise sdk.GatewayError(status, body)
        return wire.respond(rpc, **kwargs)

    wire.call_json.side_effect = respond
    assert (await query_gateway.get_mail_info()).model_dump() == {
        "available": False, "address": "", "note": _MAIL_UNAVAILABLE, "threads": [],
    }
    assert (await query_gateway.get_status()) == before
    assert (await query_gateway.list_sessions())[0].is_main
    assert (call("chat.unread_count", timeout=5) in wire.call_json.call_args_list) == probe_chat
    wire.close.assert_not_called()


@pytest.mark.parametrize("mail_status", [401, 403, 501])
async def test_gateway_mail_preserves_auth_failure_when_core_chat_has_expired(
    query_gateway, wire, mail_status
):
    await query_gateway.connect()

    def respond(method, **kwargs):
        if method == "email.mailbox.get":
            raise sdk.GatewayError(mail_status, "mail rejected")
        if method == "chat.unread_count":
            raise sdk.GatewayError(401, "chat cookie expired")
        return wire.respond(method, **kwargs)

    wire.call_json.side_effect = respond
    with pytest.raises(MuseAuthError):
        await query_gateway.get_mail_info()
    assert not (await query_gateway.get_status()).authenticated
    wire.close.assert_called_once()


async def test_gateway_connectors_and_activity_use_sdk_fields(query_gateway, wire):
    wire.responses.update(
        {
            "connectors.list": {
                "connectors": [
                    {"id": "gmail", "name": "Gmail", "state": "connected", "description": "邮箱"},
                    {"id": "calendar", "name": "Calendar", "state": "disconnected"},
                ]
            },
            "activity.list": {
                "days": [
                    {
                        "date": "2026-12-08",
                        "activities": [
                            {
                                "title": "\u2068整理早报\u2069",
                                "message_id": "msg-10",
                                "status": "completed",
                                "subtitle": "  汇总 3 条消息  ",
                                "timestamp": "2026-12-08T08:30:00Z",
                            },
                            {"title": "刷新任务", "task_label": "日程"},
                        ],
                    },
                ]
            },
        }
    )
    assert [item.model_dump() for item in await query_gateway.list_connectors()] == [
        {"connector_id": "gmail", "name": "Gmail", "state": "connected", "description": "邮箱"}
    ]
    assert [item.state for item in await query_gateway.list_connectors(connected_only=False)] == [
        "connected", "disconnected"
    ]
    (recent,) = await query_gateway.list_cloud_activity(limit=1)
    assert recent.model_dump() == {
        "activity_id": "msg-10", "title": "整理早报", "status": "completed",
        "detail": "汇总 3 条消息", "created_at": "2026-12-08T08:30:00Z",
    }
    fallback = (await query_gateway.list_cloud_activity())[1]
    assert (fallback.detail, fallback.created_at) == ("日程", "2026-12-08")
    assert wire.call_json.call_args_list[1:] == [
        call("connectors.list"), call("connectors.list"), call("activity.list"), call("activity.list")
    ]


async def test_gateway_search_uses_query_params_and_maps_sdk_hits(query_gateway, wire):
    wire.responses["chat.search"] = {
        "hits": [
            {
                "chat_event": chat_event(7, "user", "发布清单全文"),
                "session": {"session_id": "side-a", "title": "项目调研"},
                "snippet": "发布清单",
            },
            None,
            {"chat_event": chat_event(6, text="这也是发布相关记录")},
        ],
    }
    (hit,) = await query_gateway.search_messages(" 发布 ", session_id="side-a", limit=1)
    assert hit.model_dump() == {
        "session_id": "side-a", "session_title": "项目调研", "seq": 7, "role": "user",
        "snippet": "发布清单", "created_at": _LOCAL_AT,
    }
    assert wire.call_json.call_args == call(
        "chat.search", query={"query": "发布", "session_id": "side-a", "limit": 1}
    )
    hits = await query_gateway.search_messages("发布")
    assert hits[1].session_id is None and hits[1].snippet == "这也是发布相关记录"
    assert wire.call_json.call_args == call("chat.search", query={"query": "发布", "limit": 10})


async def test_gateway_files_are_scoped_metadata_with_optional_cached_urls(query_gateway, wire):
    picture_ref = "sandbox://workspace/release%20preview.png"
    picture = {
        "event_name": "delta.presentation",
        "seq": 2,
        "payload": {"data": {"images": [{"path": picture_ref, "mime": "image/png"}]}},
    }
    wire.histories["side-a"] = [
        chat_event(
            1, resources=[{"path": "sandbox://workspace/checklist.pdf", "mime": "application/pdf"}]
        ),
        picture,
        chat_event(3, text="已生成发布预览。"),
    ]
    wire.histories[None] = [
        chat_event(1, data={"files": [{"path": "sandbox://workspace/private-main.txt"}]})
    ]
    (file,) = await query_gateway.list_session_files("side-a", limit=1)
    assert file.model_dump(mode="json") == {
        "filename": "release preview.png", "kind": "image", "mime_type": "image/png",
        "source_ref": picture_ref, "seq": 2, "url": None,
    }
    assert wire.call_json.call_args.args == ("chat.history",)
    assert wire.call_json.call_args.kwargs["body"]["session_id"] == "side-a"
    assert [f.filename for f in await query_gateway.list_session_files("side-a")] == [
        "release preview.png", "checklist.pdf"
    ]
    assert [f.filename for f in await query_gateway.list_session_files()] == ["private-main.txt"]
    assert "session_id" not in wire.call_json.call_args.kwargs["body"]
    wire.download_file.assert_not_called()

    history = await query_gateway.get_history("side-a", limit=3)
    media_url = next(a.url for msg in history for a in msg.attachments if a.kind == AttachmentKind.IMAGE)
    wire.download_file.reset_mock()
    assert (await query_gateway.list_session_files("side-a", limit=1))[0].url == media_url
    wire.download_file.assert_not_called()


async def test_mock_account_queries_use_live_counts_and_realistic_rows(settings):
    muse = MockMuseGateway(settings)
    assert (await muse.get_overview_info()).model_dump() == {
        "vm_id": "vm-mock-01", "identity": "demo@muse.ai", "session_count": 2,
        "unread_count": 1, "pending_approvals_count": 0, "active_voice": "Calm",
    }
    approval = muse.enqueue_approval("发布确认", "核对发布说明")
    await muse.create_session("验收会话")
    info = await muse.get_overview_info()
    assert (info.session_count, info.pending_approvals_count) == (3, 1)
    await muse.decide_approval(approval.approval_id, "approve")
    assert (await muse.get_overview_info()).pending_approvals_count == 0

    briefing, report = await muse.list_tasks()
    assert briefing.title == "每日早报汇总" and "08:30" in briefing.schedule and briefing.enabled
    assert report.title == "周报整理提醒" and report.paused and "周五" in report.schedule
    assert [goal.title for goal in await muse.list_goals()] == [
        "完成 MuseConnect v0.2 发布", "每周技术复盘"
    ]
    mail = await muse.get_mail_info()
    assert mail.available and mail.address == "demo@muse.ai" and len(mail.threads) == 2
    assert [thread.thread_id for thread in (await muse.get_mail_info(1)).threads] == [
        mail.threads[0].thread_id
    ]
    assert [item.name for item in await muse.list_connectors()] == ["Gmail", "GitHub"]
    all_connectors = await muse.list_connectors(connected_only=False)
    assert (all_connectors[-1].name, all_connectors[-1].state) == ("Google Calendar", "disconnected")
    activity = await muse.list_cloud_activity()
    assert len(activity) == 3 and all(item.detail for item in activity)
    assert [item.activity_id for item in await muse.list_cloud_activity(1)] == [activity[0].activity_id]


async def test_mock_history_search_matches_case_insensitively_and_lists_generated_images(settings):
    muse = MockMuseGateway(settings)
    session = await muse.create_session("发布准备")
    await muse.send_message("Main Chat 的 RELEASE 清单")
    reply = await muse.send_message("画一张 Release 山景图", session_id=session.session_id)
    hits = await muse.search_messages(" rElEaSe ")
    assert {hit.session_id for hit in hits} == {None, session.session_id}
    assert any(hit.role == "user" and "Release" in hit.snippet for hit in hits)
    assert await muse.search_messages("没有这条关键词") == []
    (latest,) = await muse.search_messages("release", session_id=session.session_id, limit=1)
    assert (latest.session_title, latest.seq, latest.role) == ("发布准备", reply.last_seq, "assistant")
    (file,) = await muse.list_session_files(session.session_id, limit=1)
    assert file.kind == AttachmentKind.IMAGE and file.mime_type == "image/png"
    assert file.url == f"/api/media/{file.filename}" and file.seq == reply.last_seq
    assert (settings.media_dir / file.filename).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert await muse.list_session_files() == []


@dataclass
class _InfoChat:
    router: MessageRouter
    muse: MockMuseGateway
    store: StateStore
    channel: FakeChannel

    async def ask(self, text: str, **sender) -> str:
        previous = len(self.channel.sent)
        await self.router.handle_inbound(inbound(text, **sender))
        return "\n".join(message.text for message in self.channel.sent[previous:])


@pytest.fixture
async def info_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_InfoChat]:
    settings = isolated_settings(
        tmp_path, TTS_DEFAULT_MODE="off", PROXY_ENABLED=True, PROXY_ONLY=True,
        HTTPS_PROXY="http://127.0.0.1:7890",
    )
    muse = MockMuseGateway(settings)
    store = StateStore(settings.db_path)
    channels = ChannelRegistry()
    channel = FakeChannel(ChannelType.QQ)
    channels.register(channel)
    monkeypatch.setattr(router_module, "utc_now", lambda: _STARTED + timedelta(minutes=72))
    router = MessageRouter(settings, muse, store, channels, started_at=_STARTED)
    await store.initialize()
    try:
        yield _InfoChat(router, muse, store, channel)
    finally:
        await store.close()


async def test_info_preserves_literal_session_and_file_names(info_chat: _InfoChat, monkeypatch):
    name = "项目-_甲期_-**纪要**"
    filenames = ["muse-mock-image-_k80fag_.png", "报告-**终版**.pdf", "会议[记录]_`8`.txt"]
    monkeypatch.setattr(
        info_chat.muse, "list_session_files",
        AsyncMock(return_value=[MuseFileInfo(filename=filename) for filename in filenames]),
    )
    response = await info_chat.ask("/info files")
    assert response.splitlines()[1:] == [f"{i}. {f}" for i, f in enumerate(filenames, 1)]
    await info_chat.muse.update_session("mock-research", "rename", name)
    for command in ("/chats", "/open mock-research", "/info session", "/help"):
        assert name in await info_chat.ask(command)


async def test_admin_private_info_commands_and_aliases(info_chat: _InfoChat):
    assert "项目调研" in await info_chat.ask("/open mock-research")
    reply = await info_chat.muse.send_message("画一张发布清单插图", session_id="mock-research")
    info_chat.muse.enqueue_approval("发布确认", "核对发布说明")
    overview = await info_chat.ask("/info")
    for expected in (
        f"MuseConnect v{__version__}", "1 小时 12 分", "demo@muse.ai", "vm-mock-01",
        "会话：2", "未读：1", "待审批：1", "Calm", "在线渠道：qq", "代理：仅走代理",
        "语音模式：off", "当前会话：项目调研", "search <关键词>",
    ):
        assert expected in overview
    session = await info_chat.ask("/info session")
    for expected in ("qq", "私聊", "管理员", "项目调研", "mock-research", "语音模式：off", "更新时间："):
        assert expected in session
    assert await info_chat.ask("/info 会话") == session
    filename = reply.attachments[0].filename
    for command, expected in (
        ("files", filename), ("文件", filename),
        ("muse", "vm-mock-01"), ("账号", "demo@muse.ai"),
        ("tasks", "每日早报汇总"), ("任务", "周报整理提醒"),
        ("goals", "每周技术复盘"), ("目标", "完成 MuseConnect v0.2 发布"),
        ("mail", "v0.2 发布说明待核对"), ("邮件", "demo@muse.ai"),
        ("connectors", "GitHub"), ("连接器 all", "Google Calendar"),
        ("activity", "早报已整理"), ("动态", "项目资料检索"),
        ("search 发布清单", "画一张发布清单插图"), ("搜索 发布清单", "项目调研"),
    ):
        assert expected in await info_chat.ask(f"/info {command}")
    connected = await info_chat.ask("/info connectors")
    assert "Gmail" in connected and "Google Calendar" not in connected
    assert "Google Calendar · 未连接" in await info_chat.ask("/info connectors all")
    assert await info_chat.ask("/info search \t") == "用法：/info search <关键词>"
    assert await info_chat.ask("/info 搜索") == "用法：/info search <关键词>"
    assert await info_chat.ask("/info unknown") == overview.splitlines()[-1]
    assert "/info [子项] 信息查询" in await info_chat.ask("/help")


_ACCOUNT_METHODS = (
    "get_status", "get_overview_info", "list_sessions", "create_session", "send_message",
    "list_tasks", "list_goals", "get_mail_info", "list_connectors", "list_cloud_activity",
    "search_messages",
)


def _guard_muse_calls(muse: MockMuseGateway, monkeypatch: pytest.MonkeyPatch):
    for name in _ACCOUNT_METHODS:
        monkeypatch.setattr(muse, name, AsyncMock(side_effect=AssertionError(f"Unexpected {name}")))


@pytest.mark.parametrize(
    ("scope", "chat_id", "user_id"),
    [(ChatScope.PRIVATE, "12", "12"), (ChatScope.GROUP, "100", "10")],
    ids=["non-admin-private", "admin-group"],
)
async def test_restricted_info_is_local_or_scoped_even_before_a_binding_exists(
    info_chat: _InfoChat, monkeypatch: pytest.MonkeyPatch, scope, chat_id, user_id
):
    sender = {"scope": scope, "chat_id": chat_id, "user_id": user_id}
    session = await info_chat.muse.create_session("当前独立会话")
    reply = await info_chat.muse.send_message("画一张会话图片", session_id=session.session_id)
    private = await info_chat.muse.send_message("画一张主对话图片")
    key = info_chat.store.make_conversation_key(ChannelType.QQ, scope, chat_id)
    _guard_muse_calls(info_chat.muse, monkeypatch)
    files_query = AsyncMock(wraps=info_chat.muse.list_session_files)
    monkeypatch.setattr(info_chat.muse, "list_session_files", files_query)

    # Denials must run before session provisioning, including in a brand new chat.
    for command in (
        "muse", "账号", "tasks", "任务", "goals", "目标", "mail", "邮件", "connectors all",
        "连接器", "activity", "动态", "search 关键词", "搜索 关键词", "search",
    ):
        assert await info_chat.ask(f"/info {command}", **sender) == "此信息查询仅供管理员私聊使用。"
    assert "未绑定" in await info_chat.ask("/info", **sender)
    assert "尚未绑定" in await info_chat.ask("/info 文件", **sender)
    assert await info_chat.store.get_binding(key) is None
    files_query.assert_not_awaited()

    assert session.session_id is not None
    binding = SessionBinding(
        conversation_key=key,
        channel=ChannelType.QQ,
        chat_id=chat_id,
        scope=scope,
        muse_session_id=session.session_id,
        muse_session_title=session.title,
        voice_mode="on",
    )
    await info_chat.store.upsert_binding(binding.model_copy(update={"muse_session_id": ""}))
    assert "尚未绑定" in await info_chat.ask("/info files", **sender)
    files_query.assert_not_awaited()
    await info_chat.store.upsert_binding(binding)
    overview = await info_chat.ask("/info@DemoBot", **sender)
    assert overview.splitlines() == [
        f"MuseConnect v{__version__}",
        "当前会话：当前独立会话",
        "语音模式：on",
        "用法：/info [session | files]",
    ]
    details = await info_chat.ask("/info session", **sender)
    assert session.session_id in details and session.title in details and "语音模式：on" in details
    assert ("群聊" if scope == ChatScope.GROUP else "私聊") in details
    assert ("管理员" if user_id == "10" else "成员") in details
    response = await info_chat.ask("/info files different-session-id", **sender)
    assert reply.attachments[0].filename in response
    assert private.attachments[0].filename not in response
    files_query.assert_awaited_once_with(session.session_id)
    assert await info_chat.ask("/info unknown", **sender) == "用法：/info [session | files]"


async def test_info_does_not_reveal_a_former_admins_linked_session(
    info_chat: _InfoChat, monkeypatch: pytest.MonkeyPatch
):
    assert "项目调研" in await info_chat.ask("/open mock-research")
    info_chat.router.settings.qq_admin_users = "11"
    info_chat.router.settings.qq_allowed_users = "10,12"
    _guard_muse_calls(info_chat.muse, monkeypatch)
    files_query = AsyncMock(side_effect=AssertionError("Former admin files accessed"))
    monkeypatch.setattr(info_chat.muse, "list_session_files", files_query)
    for command in ("/info", "/info session"):
        response = await info_chat.ask(command)
        assert "未绑定" in response
        assert "项目调研" not in response and "mock-research" not in response
    assert "尚未绑定" in await info_chat.ask("/info files")
    files_query.assert_not_awaited()


async def test_info_honors_the_existing_chat_allowlist(
    info_chat: _InfoChat, monkeypatch: pytest.MonkeyPatch
):
    _guard_muse_calls(info_chat.muse, monkeypatch)
    assert not await info_chat.ask("/info", chat_id="999", user_id="999")
    assert not await info_chat.ask("/info mail", chat_id="999", scope=ChatScope.GROUP)
    assert not await info_chat.store.list_bindings()


@pytest.fixture
def info_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, AppContext]]:
    monkeypatch.setattr(main, "utc_now", lambda: _STARTED)
    monkeypatch.setattr(web_module, "utc_now", lambda: _STARTED + timedelta(seconds=3620))
    settings = isolated_settings(
        tmp_path,
        ADMIN_TOKEN=_TOKEN,
        HTTPS_PROXY="http://sample:test-secret@127.0.0.1:7890",
        PROXY_ENABLED=True,
        PROXY_ONLY=True,
        MUSE_WATCH_INTERVAL_SEC=60,
    )
    app = main.build_runtime(settings)
    with TestClient(app) as client:
        yield client, app.state.context


def test_all_info_endpoints_require_bearer_auth(info_api):
    client, _ = info_api
    for endpoint in ("overview", "tasks", "goals", "mail", "connectors", "activity", "files", "search"):
        response = client.get(f"/api/info/{endpoint}", params={"token": _TOKEN, "q": "release"})
        assert response.status_code == 401, endpoint
        assert response.json() == {"detail": "Invalid admin token"}


def test_info_overview_returns_runtime_account_and_bindings(info_api):
    client, context = info_api
    assert context.started_at == context.router.started_at == _STARTED
    context.muse.enqueue_approval("核对结果", "是否继续？")
    binding = SessionBinding(
        conversation_key="qq:private:10", channel=ChannelType.QQ, chat_id="10", scope=ChatScope.PRIVATE
    )
    assert client.portal is not None
    client.portal.call(context.store.upsert_binding, binding)
    expected_binding = client.portal.call(context.store.get_binding, binding.conversation_key)
    response = client.get("/api/info/overview", headers=_HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "version": __version__,
        "mock_mode": True,
        "started_at": "2026-12-08T00:00:00Z",
        "uptime_sec": 3620,
        "gateway": client.portal.call(context.muse.get_status).model_dump(mode="json"),
        "muse": {
            "identity": "demo@muse.ai", "vm_id": "vm-mock-01", "session_count": 2,
            "unread_count": 1, "pending_approvals_count": 1, "active_voice": "Calm",
        },
        "channels": [
            {"channel": name, "enabled": False, "connected": False, "detail": "Disabled", "extra": {}}
            for name in ("qq", "telegram")
        ],
        "proxy": {
            "enabled": True, "proxy_only": True, "source": "env",
            "default_proxy_masked": "http://sample:***@127.0.0.1:7890",
        },
        "media": {
            "stt_configured": False,
            "stt_model": "whisper-1",
            "tts_provider": "edge",
            "tts_configured": True,
            "tts_model": "",
            "tts_voice": "zh-CN-XiaoxiaoNeural",
            "tts_default_mode": "auto",
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
        },
        "active_bindings_count": 1,
        "bindings": [expected_binding.model_dump(mode="json")],
    }


@pytest.mark.parametrize("failure", ["not-authenticated", "transport-error", "expired-cookie"])
def test_info_overview_keeps_runtime_available_when_muse_is_unavailable(
    info_api, monkeypatch: pytest.MonkeyPatch, failure,
):
    client, context = info_api
    if failure == "not-authenticated":
        assert client.portal is not None
        client.portal.call(context.muse.close)
    error = MuseAuthError("expired") if failure == "expired-cookie" else MuseGatewayError("offline")
    overview = AsyncMock(side_effect=error)
    monkeypatch.setattr(context.muse, "get_overview_info", overview)
    response = client.get("/api/info/overview", headers=_HEADERS)
    assert response.status_code == 200
    data = response.json()
    assert data["muse"] == MuseOverviewInfo().model_dump()
    assert data["uptime_sec"] == 3620 and data["version"] == __version__
    assert data["channels"] and data["proxy"]["proxy_only"] and data["media"]["tts_voice"]
    assert data["bindings"] == [] and data["active_bindings_count"] == 0
    if failure == "not-authenticated":
        assert not data["gateway"]["authenticated"]
        overview.assert_not_awaited()
    else:
        overview.assert_awaited_once_with()


def test_info_api_account_list_shapes_and_filters(info_api):
    client, _ = info_api

    def get(endpoint, **params):
        response = client.get(f"/api/info/{endpoint}", params=params, headers=_HEADERS)
        assert response.status_code == 200, response.text
        return response.json()

    tasks = get("tasks")
    assert list(tasks) == ["tasks"] and len(tasks["tasks"]) == 2 and tasks["tasks"][1]["paused"]
    assert set(tasks["tasks"][0]) == {
        "task_id", "title", "schedule", "enabled", "paused", "next_run_at", "last_status"
    }
    goals = get("goals")
    assert list(goals) == ["goals"] and len(goals["goals"]) == 2
    assert set(goals["goals"][0]) == {"goal_id", "title", "status", "summary"}
    mail = get("mail", limit=1)
    assert set(mail) == {"available", "address", "note", "threads"}
    assert mail["available"] and mail["address"] == "demo@muse.ai" and len(mail["threads"]) == 1
    assert set(mail["threads"][0]) == {"thread_id", "subject", "sender", "snippet", "updated_at", "unread"}
    default_connectors = get("connectors")
    assert list(default_connectors) == ["connectors"]
    assert [item["state"] for item in default_connectors["connectors"]] == ["connected", "connected"]
    connectors = get("connectors", connected_only="false")["connectors"]
    assert connectors[-1]["name"] == "Google Calendar" and connectors[-1]["state"] == "disconnected"
    assert set(connectors[-1]) == {"connector_id", "name", "state", "description"}
    activity = get("activity", limit=1)
    assert list(activity) == ["activities"] and len(activity["activities"]) == 1
    assert set(activity["activities"][0]) == {"activity_id", "title", "status", "detail", "created_at"}


def test_info_api_search_and_file_queries_use_the_requested_session(info_api):
    client, _ = info_api

    def query(endpoint, **params):
        response = client.get(f"/api/info/{endpoint}", params=params, headers=_HEADERS)
        assert response.status_code == 200, response.text
        return response.json()

    def draw(session_id):
        response = client.post(
            "/api/chat/send", json={"text": "画一张 Release 插图", "session_id": session_id},
            headers=_HEADERS,
        )
        assert response.status_code == 200, response.text
        return response.json()["reply"]["attachments"][0]

    main_file = draw(None)
    side_file = draw("mock-research")
    files = query("files", session_id="", limit=1)
    assert files["session_id"] is None and len(files["files"]) == 1
    assert files["files"][0]["filename"] == main_file["filename"]
    assert query("files") == files
    side = query("files", session_id="mock-research")
    assert side["session_id"] == "mock-research"
    assert set(side["files"][0]) == {"filename", "kind", "mime_type", "source_ref", "seq", "url"}
    assert side["files"][0]["kind"] == "image" and side["files"][0]["url"] == side_file["url"]
    media = client.get(side_file["url"], headers=_HEADERS)
    assert media.status_code == 200 and media.content.startswith(b"\x89PNG\r\n\x1a\n")

    hits = query("search", q="  RELEASE  ", session_id="")
    assert set(hits) == {"query", "session_id", "hits"}
    assert hits["query"] == "RELEASE" and hits["session_id"] is None
    assert {hit["session_id"] for hit in hits["hits"]} == {None, "mock-research"}
    scoped = query("search", q="release", session_id="mock-research", limit=1)
    assert scoped["session_id"] == "mock-research"
    (hit,) = scoped["hits"]
    assert hit["session_id"] == "mock-research"
    assert set(hit) == {"session_id", "session_title", "seq", "role", "snippet", "created_at"}
    assert "Release" in hit["snippet"]


def test_console_session_management_preserves_history_and_active_list(info_api):
    client, context = info_api
    sid = "mock-research"
    path = "/api/chats/action"

    def update(action, **fields):
        response = client.post(
            path, headers=_HEADERS, json={"session_id": sid, "action": action, **fields}
        )
        assert response.status_code == 200, response.text
        return next(row for row in response.json()["sessions"] if row["session_id"] == sid)

    history = f"/api/chats/messages?session_id={sid}"
    original = client.get(history, headers=_HEADERS).json()["messages"]
    assert update("rename", title="  项目评审  ")["title"] == "项目评审"
    assert update("pin")["pinned"]
    assert not update("unpin")["pinned"]
    assert update("archive")["archived"]
    active = client.get("/api/chats", headers=_HEADERS).json()["sessions"]
    assert len(active) == 1 and active[0]["is_main"]
    all_rows = client.get("/api/chats?include_archived=true", headers=_HEADERS).json()["sessions"]
    assert all_rows[1]["archived"] and all_rows[1]["title"] == "项目评审"
    stale_send = client.post(
        "/api/chat/send", headers=_HEADERS, json={"session_id": sid, "text": "另一窗口发来"}
    )
    assert stale_send.status_code == 409
    media_dir = context.settings.media_dir
    before = list(media_dir.glob("*"))
    attachment = client.post(
        "/api/chat/send", headers=_HEADERS, data={"session_id": sid},
        files={"files": ("draft.txt", b"not sent", "text/plain")},
    )
    assert attachment.status_code == 409 and list(media_dir.glob("*")) == before
    assert client.get(history, headers=_HEADERS).json()["messages"] == original
    for action in ("pin", "rename", "archive"):
        body = {"session_id": sid, "action": action, "title": "无效操作"}
        assert client.post(path, headers=_HEADERS, json=body).status_code == 409
    assert not update("unarchive")["archived"]
    restored = client.get("/api/chats", headers=_HEADERS).json()["sessions"]
    assert restored == [*active, {**all_rows[1], "archived": False}]
    events = client.get("/api/activities", headers=_HEADERS).json()["activities"]
    session_events = [event for event in events if event["kind"] == "session"]
    assert len(session_events) == 5 and all(event["session_id"] == sid for event in session_events)


def test_archive_rejects_active_acp_and_compat_sessions(info_api):
    client, _ = info_api
    acp = client.post("/api/acp/sessions", headers=_HEADERS, json={"title": "开发"})
    assert acp.status_code == 200
    reply = client.post(
        "/v1/chat/completions", headers=_HEADERS,
        json={"model": "muse", "messages": [{"role": "user", "content": "测试"}]},
    )
    assert reply.status_code == 200
    compat = client.get("/api/compat/status", headers=_HEADERS).json()["sessions"]
    for sid in [acp.json()["session"]["session_id"], compat[0]["session_id"]]:
        result = client.post(
            "/api/chats/action", headers=_HEADERS, json={"session_id": sid, "action": "archive"}
        )
        assert result.status_code == 409
        assert "ACP 或 API" in result.json()["detail"]


def test_chat_action_guards_and_unconfirmed_write(info_api, monkeypatch):
    client, context = info_api
    path = "/api/chats/action"
    sid = "mock-research"
    body = {"session_id": sid, "action": "archive"}
    assert client.post(path, json=body).status_code == 401
    for override, status in [
        ({"session_id": ""}, 400),
        ({"session_id": "unknown"}, 404),
        ({"action": "rename", "title": "  "}, 400),
        ({"action": "unarchive"}, 409),
        ({"action": "delete"}, 422),
    ]:
        assert client.post(path, headers=_HEADERS, json=body | override).status_code == status
    with monkeypatch.context() as patch:
        patch.setattr(context.router, "session_busy", lambda _sid: True)
        assert client.post(path, headers=_HEADERS, json=body).status_code == 409
    assert client.portal is not None
    binding = SessionBinding(
        conversation_key="qq:private:10",
        channel=ChannelType.QQ,
        chat_id="10",
        scope=ChatScope.PRIVATE,
        muse_session_id=sid,
    )
    client.portal.call(context.store.upsert_binding, binding)
    rename = {**body, "action": "rename", "title": "跨平台的新名称"}
    assert client.post(path, headers=_HEADERS, json=rename).status_code == 200
    linked = client.portal.call(context.store.get_binding, binding.conversation_key)
    assert linked.muse_session_title == rename["title"] and linked.muse_session_id == sid
    update = AsyncMock()
    monkeypatch.setattr(context.muse, "update_session", update)
    assert client.post(path, headers=_HEADERS, json=body).status_code == 409
    update.assert_not_awaited()
    response = client.post(path, headers=_HEADERS, json=body | {"action": "pin"})
    assert response.status_code == 502
    update.assert_awaited_once_with(sid, "pin", "")


def test_history_cursor_pages_from_search_hit_without_crossing_sessions(info_api):
    client, _ = info_api
    for sid in ("mock-research", None, "mock-research"):
        response = client.post(
            "/api/chat/send", json={"session_id": sid, "text": "历史翻页"}, headers=_HEADERS
        )
        assert response.status_code == 200
    path = "/api/chats/messages"
    params = {"session_id": "mock-research"}
    full = client.get(path, params=params, headers=_HEADERS).json()["messages"]
    newest = client.get(path, params={**params, "limit": 3}, headers=_HEADERS).json()["messages"]
    older = client.get(
        path, params={**params, "before_seq": newest[0]["seq"]}, headers=_HEADERS
    ).json()
    assert older["session_id"] == "mock-research"
    assert older["messages"] and older["messages"] + newest == full
    assert all(row["session_id"] == "mock-research" for row in full)
    hits = client.get(
        "/api/info/search", params={**params, "q": "历史翻页"}, headers=_HEADERS
    ).json()["hits"]
    hit = hits[-1]
    context = client.get(
        path, params={**params, "before_seq": hit["seq"] + 4, "limit": 7}, headers=_HEADERS
    )
    assert any(
        row["seq"] == hit["seq"] and row["text"] == hit["snippet"]
        for row in context.json()["messages"]
    )
    assert client.get(path, params={"before_seq": 1}, headers=_HEADERS).json() == {
        "session_id": None,
        "messages": [],
    }


def test_info_api_validates_query_text_and_limits_before_calling_muse(info_api, monkeypatch):
    client, context = info_api
    search = AsyncMock(side_effect=AssertionError("Invalid search reached the gateway"))
    monkeypatch.setattr(context.muse, "search_messages", search)
    for params in ({}, {"q": " \t\u3000 "}):
        response = client.get("/api/info/search", params=params, headers=_HEADERS)
        assert response.status_code == 400
        assert response.json() == {"detail": "请输入搜索关键词。"}
    for endpoint, upper in (("mail", 50), ("activity", 50), ("files", 100), ("search", 50)):
        for limit in (0, upper + 1):
            response = client.get(
                f"/api/info/{endpoint}", params={"q": "release", "limit": limit}, headers=_HEADERS
            )
            assert response.status_code == 422, (endpoint, limit, response.text)
    search.assert_not_awaited()


def test_info_upload_files_endpoint_uploads_and_lists_workspace_files(info_api):
    client, _context = info_api

    bad_ct = client.post("/api/info/files/upload", json={"files": []}, headers=_HEADERS)
    assert bad_ct.status_code == 415

    empty = client.post(
        "/api/info/files/upload", files={"note": (None, "none")}, headers=_HEADERS
    )
    assert empty.status_code == 400

    response = client.post(
        "/api/info/files/upload",
        files=[
            ("files", ("report.pdf", b"%PDF-1.7\nupload test\n", "application/pdf")),
            ("files", ("notes.txt", b"hello muse workspace", "text/plain")),
        ],
        headers=_HEADERS,
    )
    assert response.status_code == 200, response.text
    uploaded = response.json()["files"]
    assert [item["filename"] for item in uploaded] == ["report.pdf", "notes.txt"]
    assert all(item["source_ref"].startswith("sandbox://workspace/user/files/") for item in uploaded)
    assert all(item["url"].startswith("/api/media/") for item in uploaded)

    download = client.get(uploaded[0]["url"], headers=_HEADERS)
    assert download.status_code == 200 and download.content == b"%PDF-1.7\nupload test\n"

    listed = client.get("/api/info/files", headers=_HEADERS)
    assert listed.status_code == 200
    listed_names = [item["filename"] for item in listed.json()["files"]]
    assert "report.pdf" in listed_names and "notes.txt" in listed_names
