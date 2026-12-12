"""Issue #3: follow the real Muse history reader through to DingTalk's HTTP boundary."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from muse_cli.gateway import GatewayError

from muse_connect.channels.dingtalk import DingTalkAdapter
from muse_connect.main import build_runtime
from muse_connect.models import ChannelType, ChatScope, SessionBinding
from muse_connect.muse import followups, gateway
from tests.test_dingtalk_discord import _WEBHOOK, _dt_message, _dt_token, _dt_webhook
from tests.test_dingtalk_discord import mock_http as mock_http
from tests.test_muse import AT_MS, chat_event
from tests.test_muse import settings as settings
from tests.test_muse import wire as wire


@pytest.fixture
async def ding(settings, wire, mock_http):
    settings.dingtalk_enabled = True
    settings.dingtalk_client_id = "test-robot"
    settings.dingtalk_client_secret = "test-secret"
    settings.dingtalk_admin_users = "staff-1,staff-2"
    settings.dingtalk_allowed_groups = "group-1"
    settings.muse_reply_timeout_sec = 240
    settings.muse_connect_mock = False
    wire.responses["egress.approvals"] = {"pending_approvals": []}
    wire.responses["session.start"] = {"session_id": "side"}
    wire.responses["session.rename"] = {}
    sent = []

    def http(request):
        if request.url.path.endswith("/accessToken"):
            return _dt_token()
        if request.url.path == "/media/upload":
            return httpx.Response(200, json={"errcode": 0, "media_id": "@test-file"})
        body = json.loads(request.content)
        if str(request.url) == _WEBHOOK:
            if any(target == "hook" for target, _ in sent):
                return httpx.Response(200, json={"errcode": 300001, "errmsg": "session 已过期"})
            sent.append(("hook", body["markdown"]["text"]))
            return httpx.Response(200, json={"errcode": 0, "messageId": f"out-{len(sent)}"})
        if request.url.path.endswith(("Recall", "/recall")):
            return httpx.Response(200, json={"successResult": body["processQueryKeys"]})
        target = body.get("openConversationId") or body["userIds"][0]
        param = json.loads(body["msgParam"])
        if body["msgKey"] != "sampleText":
            sent.append((target, param.get("text") or param.get("photoURL") or param["mediaId"]))
        return httpx.Response(200, json={"processQueryKey": f"id-{len(sent)}"})

    mock_http(http)
    context = build_runtime(settings).state.context
    await context.store.initialize()
    adapter = DingTalkAdapter(settings)
    adapter.set_inbound_handler(context.router.handle_inbound)
    adapter._connected = True
    context.channels.register(adapter)
    wire.histories[None] = []
    wire.histories["side"] = []
    try:
        await context.watcher.poll_once()
        yield context, adapter, sent
    finally:
        await adapter.stop()
        await context.muse.close()
        await context.store.close()


async def ask(adapter, wire, *, group=False, hook=False):
    sid = "side" if group else None
    history = wire.histories[sid]

    def submit(method, body):
        assert method == "chat.stream" and body.get("session_id") == sid
        history.extend(
            [
                chat_event(11, "user", "盘点"),
                chat_event(12, text="正在清点", reply_to_message_id="msg-11"),
            ]
        )

    wire._open.side_effect = submit
    await adapter._handle_message(
        _dt_message(
            conversationType="2" if group else "1",
            conversationId="group-1",
            isInAtList=True,
            text={"content": "盘点"},
            **(_dt_webhook() if hook else {}),
        )
    )
    return history


@pytest.mark.parametrize("group", [False, True])
async def test_late_result_and_file_go_only_to_original_chat(ding, wire, group):
    context, adapter, sent = ding
    await context.router.push_manager.update(
        context.store,
        {
            "enabled": False,
            "channels": ["qq", "telegram"],
            "watch_bound_sessions": False,
            "forward_mode": "proactive_only",
        },
    )
    history = await ask(adapter, wire, group=group)
    target = "group-1" if group else "staff-1"
    assert sent == [(target, "正在清点")]
    await context.watcher.poll_once()
    history.extend(
        [
            chat_event(13, text="清点完毕", reply_to_message_id="msg-11")
            | {"occurred_at_ms": AT_MS + 38_000},
            chat_event(
                14,
                reply_to_message_id="msg-13",
                data={"files": [{"path": "sandbox://workspace/report.pdf"}]},
            )
            | {"event_name": "delta.presentation", "occurred_at_ms": AT_MS + 39_000},
            chat_event(15, text="定时提醒", reply_to_message_id="msg-15"),
        ]
    )
    await context.watcher.poll_once()
    await context.watcher.poll_once()
    assert sent == [(target, "正在清点"), (target, "清点完毕"), (target, "@test-file")]
    assert wire._open.call_count == 1


async def test_delayed_unquoted_after_new_binding_does_not_skip_or_broadcast(ding, wire):
    context, adapter, sent = ding
    history = await ask(adapter, wire, group=True)
    await context.store.upsert_binding(
        SessionBinding(
            channel=ChannelType.DINGTALK,
            conversation_key="dingtalk:private:staff-2",
            scope=ChatScope.PRIVATE,
            chat_id="staff-2",
            muse_session_id="side",
        )
    )
    history.extend([chat_event(13, text="第二条"), chat_event(14, text="第三条")])
    # First side poll occurs after the answer; the new chat must not snapshot past it.
    await context.watcher.poll_once()
    assert sent == [("group-1", "正在清点"), ("group-1", "第二条"), ("group-1", "第三条")]


async def test_shared_main_does_not_leak_replies_to_another_admin(ding, wire):
    context, adapter, sent = ding
    history = await ask(adapter, wire)
    history.extend(
        [
            chat_event(13, text="第二条", reply_to_message_id="msg-12"),
            chat_event(14, text="真正的提醒", reply_to_message_id="msg-14"),
        ]
    )
    await context.watcher.poll_once()
    assert sent == [
        ("staff-1", "正在清点"),
        ("staff-1", "第二条"),
        ("staff-1", "真正的提醒"),
        ("staff-2", "真正的提醒"),
    ]


async def test_web_turn_breaks_implicit_link_but_explicit_quote_survives(ding, wire):
    context, adapter, sent = ding
    await context.router.push_manager.update(context.store, {"enabled": False})
    history = await ask(adapter, wire)
    history.extend(
        [
            chat_event(13, "user", "来自网页"),
            chat_event(14, text="网页的内容"),
            chat_event(15, text="别的请求", reply_to_message_id="msg-13"),
            chat_event(16, text="原问题的结果", reply_to_message_id="msg-11"),
        ]
    )
    await context.watcher.poll_once()
    history.append(chat_event(17, text="另一条网页结果"))
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点"), ("staff-1", "原问题的结果")]


async def test_reconnect_retries_direct_result_without_resending_prompt(ding, wire):
    context, adapter, sent = ding
    history = await ask(adapter, wire)
    history.append(chat_event(13, text="第二条", reply_to_message_id="msg-11"))
    adapter._connected = False
    await context.watcher.poll_once()
    assert not await context.store.is_event_handled("main:seq:13")
    adapter._connected = True
    await context.watcher.poll_once()
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点"), ("staff-1", "第二条")]
    assert wire._open.call_count == 1


@pytest.mark.parametrize("group", [False, True])
async def test_webhook_expires_and_draft_finishes_at_new_sequence(ding, wire, group):
    context, adapter, sent = ding
    history = await ask(adapter, wire, group=group, hook=True)
    target = "group-1" if group else "staff-1"
    history.append(chat_event(13, text="半截", status=None, reply_to_message_id="msg-12"))
    await context.watcher.poll_once()
    assert sent == [("hook", "正在清点")]
    history.extend(
        [
            chat_event(14, text="完成的第二条", message_id="msg-13", reply_to_message_id="msg-12"),
            chat_event(15, text="第三条", reply_to_message_id="msg-13"),
        ]
    )
    await context.watcher.poll_once()
    await context.watcher.poll_once()
    assert sent == [("hook", "正在清点"), (target, "完成的第二条"), (target, "第三条")]
    assert not adapter._webhooks
    assert wire._open.call_count == 1


async def test_rebind_and_revoked_access_do_not_redirect_private_results(ding, wire):
    context, adapter, sent = ding
    history = await ask(adapter, wire)
    context.settings.dingtalk_admin_users = "staff-2"
    history.append(chat_event(13, text="权限已撤销", reply_to_message_id="msg-11"))
    await context.watcher.poll_once()
    context.settings.dingtalk_admin_users = "staff-1,staff-2"
    await context.store.upsert_binding(
        SessionBinding(
            channel=ChannelType.DINGTALK,
            conversation_key="dingtalk:private:staff-1",
            scope=ChatScope.PRIVATE,
            chat_id="staff-1",
            muse_session_id="side",
        )
    )
    history.append(chat_event(14, text="已切换对话", reply_to_message_id="msg-11"))
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点")]


async def test_dingtalk_interjection_and_followups_keep_both_prompt_ids(ding, wire, monkeypatch):
    context, adapter, sent = ding
    await context.router.push_manager.update(context.store, {"enabled": False})
    monkeypatch.setattr(gateway, "_POLL_INTERVAL", 0.005)
    context.settings.muse_interject_enabled = True
    history = wire.histories[None]

    def submit(method, body):
        text = body["items"][0]["text"]
        if text == "第一问":
            history.append(chat_event(11, "user", text))
        else:
            history.extend(
                [
                    chat_event(12, "user", text),
                    chat_event(13, text="已收到", reply_to_message_id="msg-11"),
                    chat_event(14, text="正在整理", reply_to_message_id="msg-12"),
                ]
            )

    wire._open.side_effect = submit
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(adapter._handle_message(_dt_message(text={"content": "第一问"})))
        while None not in context.muse._turns:
            await asyncio.sleep(0.005)
        assert not first.done()
        await adapter._handle_message(_dt_message(msgId="dm-2", text={"content": "补充条件"}))
    assert wire._open.call_count == 2
    history.extend(
        [
            chat_event(15, text="第一问结果", reply_to_message_id="msg-11"),
            chat_event(16, text="第二问结果", reply_to_message_id="msg-12"),
        ]
    )
    await context.watcher.poll_once()
    assert [text for _, text in sent] == ["已收到", "正在整理", "第一问结果", "第二问结果"]


async def test_failed_delivery_does_not_repeat_or_hold_later_replies_and_approvals(
    ding, wire, monkeypatch
):
    context, adapter, sent = ding
    history = await ask(adapter, wire)
    history.extend(
        [
            chat_event(13, text="回执未知", reply_to_message_id="msg-11"),
            chat_event(14, text="第三条", reply_to_message_id="msg-11"),
        ]
    )
    original = adapter.send

    async def fail_one(message):
        if message.text == "回执未知":
            raise httpx.ReadTimeout("sensitive")
        return await original(message)

    send = AsyncMock(side_effect=fail_one)
    monkeypatch.setattr(adapter, "send", send)
    approvals = AsyncMock(return_value=[])
    monkeypatch.setattr(context.muse, "list_pending_approvals", approvals)
    await context.watcher.poll_once()
    await context.watcher.poll_once()
    assert send.await_count == 2 and approvals.await_count == 2
    assert sent == [("staff-1", "正在清点"), ("staff-1", "第三条")]
    events = await context.store.list_activities()
    assert any(e.level == "error" and e.metadata.get("seq") == 13 for e in events)
    assert "sensitive" not in str(events)


async def test_direct_tracking_is_time_bounded(ding, wire, monkeypatch):
    context, adapter, sent = ding
    clock = 0
    monkeypatch.setattr(followups, "monotonic", lambda: clock)
    await context.router.push_manager.update(context.store, {"enabled": False})
    history = await ask(adapter, wire)
    clock = 38
    history.append(chat_event(13, text="任务完成"))
    await context.watcher.poll_once()
    clock = 241
    history.append(chat_event(14, text="很久以后的其他消息"))
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点"), ("staff-1", "任务完成")]
    assert context.muse.followup_cursors() == {}


async def test_offline_direct_result_is_never_reclassified_as_a_broadcast(ding, wire, monkeypatch):
    context, adapter, sent = ding
    clock = 0
    monkeypatch.setattr(followups, "monotonic", lambda: clock)
    history = await ask(adapter, wire)
    adapter._connected = False
    history.append(chat_event(13, text="个人结果", reply_to_message_id="msg-11"))
    await context.watcher.poll_once()
    clock = 241
    adapter._connected = True
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点"), ("staff-1", "个人结果")]


async def test_attachment_not_ready_then_quoted_in_next_turn(ding, wire):
    context, adapter, sent = ding
    history = await ask(adapter, wire)
    wire.download_file.side_effect = [GatewayError(404, "not available yet"), b"%PDF-1.7 test"]
    history.append(
        chat_event(
            13,
            reply_to_message_id="msg-12",
            data={"files": [{"path": "sandbox://workspace/summary.pdf"}]},
        )
        | {"event_name": "delta.presentation"}
    )
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点")]
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点"), ("staff-1", "@test-file")]
    assert wire.download_file.call_count == 2

    def respond(method, body):
        items = body["items"]
        assert any(item["type"] == "file" for item in items)
        text = next(item["text"] for item in items if item["type"] == "text")
        assert "[引用 Muse]" in text and "summary" in text and "解释" in text
        history.extend([chat_event(14, "user", text), chat_event(15, text="解释完成")])

    wire._open.side_effect = respond
    await adapter._handle_message(
        _dt_message(
            msgId="dm-2",
            text={"content": "解释", "isReplyMsg": True, "originalMsgId": "id-2"},
        )
    )
    assert sent[-1] == ("staff-1", "解释完成")


async def test_oldest_snapshot_includes_a_completed_followup(ding, wire):
    context, adapter, sent = ding
    context.watcher.main_last_seq = None
    await context.store.set_kv("muse:main_last_seq", "invalid")
    history = await ask(adapter, wire)
    history.append(chat_event(13, text="第二条"))
    await context.watcher.poll_once()
    assert sent == [("staff-1", "正在清点"), ("staff-1", "第二条")]


async def test_rejected_initial_bubble_does_not_suppress_later_bubbles(ding, wire, monkeypatch):
    context, adapter, sent = ding
    history = wire.histories[None]

    def submit(method, body):
        history.extend(
            [
                chat_event(11, "user", "盘点"),
                chat_event(12, text="第一条"),
                chat_event(13, text="第二条"),
                chat_event(14, text="第三条"),
            ]
        )

    wire._open.side_effect = submit
    original = adapter.send

    async def reject(message):
        if message.text == "第二条":
            raise RuntimeError("not delivered")
        return await original(message)

    monkeypatch.setattr(adapter, "send", reject)
    await adapter._handle_message(_dt_message(text={"content": "盘点"}))
    await context.watcher.poll_once()
    assert sent == [("staff-1", "第一条"), ("staff-1", "第三条")]
    assert any(
        e.level == "error" and e.metadata.get("seq") == 13
        for e in await context.store.list_activities()
    )
