"""Proactive polling and forwarding across Main Chat and bound side chats."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, call

import pytest

from muse_connect.models import SessionBinding
from muse_connect.muse import gateway as gateway_module
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.muse.gateway import MuseGateway
from muse_connect.muse.mock import MockMuseGateway
from tests.test_muse import chat_event, make_watcher
from tests.test_muse import settings as settings
from tests.test_muse import store as store
from tests.test_muse import wire as wire

MAIN_CURSOR = "muse:main_last_seq"
MOCK_SIDE = "mock-research"
SIDE_CURSOR = f"muse:session_last_seq:{MOCK_SIDE}"


@pytest.fixture
def mock_muse(settings):
    return MockMuseGateway(settings)


async def bind(store, session_id, chat_id):
    return await store.upsert_binding(
        SessionBinding(
            conversation_key=f"qq:private:{chat_id}",
            channel="qq",
            scope="private",
            chat_id=chat_id,
            muse_session_id=session_id,
        )
    )


async def test_session_poll_holds_presentation_until_earlier_draft_completes(
    settings, wire, monkeypatch
):
    monkeypatch.setattr(gateway_module, "_PAGE_SIZE", 1)
    presentation = chat_event(
        12,
        reply_to_message_id="msg-11",
        data={"files": [{"path": "sandbox://workspace/report.pdf"}]},
    ) | {"event_name": "delta.presentation"}
    history = wire.histories[None] = [
        chat_event(10, "user", "请整理报告"),
        chat_event(11, text="正在写报告", status=None),
        presentation,
    ]
    gateway = MuseGateway(settings)

    first = await gateway.poll_session_events(None, 10)
    assert first.has_in_flight and first.safe_cursor == 10
    assert first.messages == []
    wire.download_file.assert_not_called()

    history[1] = chat_event(11, text="报告已完成", status="completed")
    completed = await gateway.poll_session_events(None, first.safe_cursor)
    assert not completed.has_in_flight and completed.safe_cursor == 12
    assert [message.seq for message in completed.messages] == [11, 12]
    assert completed.messages[1].attachments[0].mime_type == "application/pdf"
    wire.download_file.assert_called_once_with("/media/raw/workspace/report.pdf")


async def test_session_poll_includes_delayed_quotes_by_default(settings, wire):
    wire.histories[None] = [
        chat_event(11, text="定时提醒", reply_to_message_id="msg-11"),
        chat_event(12, text="稍后完成的回复", reply_to_message_id="msg-8"),
        chat_event(13, text="处理中", status=None, channel="commentary"),
        chat_event(14, "user", "知道了"),
    ]
    gateway = MuseGateway(settings)

    all_unhandled = await gateway.poll_session_events(None, 10)
    proactive_only = await gateway.poll_session_events(None, 10, include_quoted=False)
    assert [message.seq for message in all_unhandled.messages] == [11, 12]
    assert [message.seq for message in proactive_only.messages] == [11]
    assert not all_unhandled.has_in_flight and not proactive_only.has_in_flight
    assert all_unhandled.safe_cursor == proactive_only.safe_cursor == 14


async def test_session_poll_excludes_quoted_drafts_from_proactive_only_barrier(settings, wire):
    wire.histories[None] = [
        chat_event(10, "user", "之前的问题"),
        chat_event(11, text="还在回复", status=None, reply_to_message_id="msg-10"),
        chat_event(12, text="定时提醒", reply_to_message_id="msg-12"),
    ]
    gateway = MuseGateway(settings)

    all_unhandled = await gateway.poll_session_events(None, 9)
    assert all_unhandled.has_in_flight and all_unhandled.safe_cursor == 10
    assert all_unhandled.messages == []

    proactive_only = await gateway.poll_session_events(None, 9, include_quoted=False)
    assert not proactive_only.has_in_flight and proactive_only.safe_cursor == 12
    assert [message.seq for message in proactive_only.messages] == [12]


async def test_side_history_pagination_keeps_session_id_and_stops_at_cursor(
    settings, wire, monkeypatch
):
    monkeypatch.setattr(gateway_module, "_PAGE_SIZE", 2)
    wire.histories[None] = [chat_event(13, text="Main Chat only")]
    wire.histories["side-1"] = [chat_event(seq, text=f"Side message {seq}") for seq in range(8, 13)]
    gateway = MuseGateway(settings)

    result = await gateway.poll_session_events("side-1", 9)

    assert [(message.seq, message.session_id) for message in result.messages] == [
        (10, "side-1"),
        (11, "side-1"),
        (12, "side-1"),
    ]
    assert result.safe_cursor == 12
    assert [item for item in wire.call_json.call_args_list if item.args == ("chat.history",)] == [
        call("chat.history", body={"limit": 2, "session_id": "side-1"}, timeout=None),
        call("chat.history", body={"limit": 2, "session_id": "side-1", "before_seq": 11}, timeout=None),
    ]


async def test_mock_polling_isolates_sessions_and_skips_progress_messages(mock_muse):
    main = mock_muse.inject_proactive_message("Main Chat notice")
    side = mock_muse.inject_proactive_message("Side chat notice", session_id=MOCK_SIDE)
    main_result = await mock_muse.poll_session_events(None, main.seq - 1)
    side_result = await mock_muse.poll_session_events(MOCK_SIDE, main.seq)
    assert main_result.messages == [main] and main_result.safe_cursor == main.seq
    assert side_result.messages == [side] and side_result.safe_cursor == side.seq
    assert not main_result.has_in_flight and not side_result.has_in_flight

    async def check_progress(_):
        (commentary,) = await mock_muse.get_history(MOCK_SIDE, limit=1)
        result = await mock_muse.poll_session_events(MOCK_SIDE, side.seq)
        assert commentary.is_commentary
        assert result.messages == [] and result.safe_cursor == commentary.seq

    reply = await mock_muse.send_message("Continue", session_id=MOCK_SIDE, on_progress=check_progress)
    result = await mock_muse.poll_session_events(MOCK_SIDE, side.seq)
    assert result.messages == reply.messages and result.safe_cursor == reply.last_seq


async def test_watcher_dedups_main_turns_and_resumes_delayed_forwarding(settings, store, wire):
    wire.responses["egress.approvals"] = {"pending_approvals": []}
    history = wire.histories[None] = [chat_event(10, "user", "原始请求")]
    watcher = make_watcher(MuseGateway(settings), store)
    await watcher.poll_once()

    await store.mark_event_handled("main:seq:11", origin_channel="qq")
    history.extend(
        [
            chat_event(11, text="QQ 已经收到的回复", reply_to_message_id="msg-10"),
            chat_event(12, text="定时提醒", reply_to_message_id="msg-12"),
            chat_event(13, text="任务未完成", status=None, reply_to_message_id="msg-10"),
            chat_event(14, text="另一个提醒", reply_to_message_id="msg-14"),
            chat_event(15, "system", "状态更新"),
        ]
    )
    assert (await watcher.poll_now())["forwarded"] == 1
    assert await store.get_kv(MAIN_CURSOR) == "12"

    history[3] = chat_event(13, text="任务已完成", reply_to_message_id="msg-10")
    assert (await watcher.poll_now())["forwarded"] == 2
    assert (await watcher.poll_now())["forwarded"] == 0
    assert [item.args[0].seq for item in watcher.on_proactive_message.await_args_list] == [12, 13, 14]
    assert watcher.forwarded_count == 3
    assert await store.get_kv(MAIN_CURSOR) == "15"
    for seq in (12, 13, 14):
        assert await store.is_event_handled(f"main:seq:{seq}")


async def test_watcher_snapshots_side_history_and_fans_out_once_per_binding(
    mock_muse, store, monkeypatch
):
    first = await bind(store, MOCK_SIDE, "100")
    second = await bind(store, MOCK_SIDE, "200")
    await bind(store, None, "300")
    old = mock_muse.inject_proactive_message("Historical update", session_id=MOCK_SIDE)
    polls = AsyncMock(wraps=mock_muse.poll_session_events)
    monkeypatch.setattr(mock_muse, "poll_session_events", polls)
    deliver = AsyncMock()
    watcher = make_watcher(
        mock_muse,
        store,
        should_watch_bound_sessions=lambda: True,
        should_include_quoted=lambda: False,
        on_bound_session_message=deliver,
    )

    initial = await watcher.poll_now()
    main_cursor = watcher.main_last_seq
    assert initial["forwarded"] == 0 and initial["watched_sessions"] == 2
    assert await store.get_kv(SIDE_CURSOR) == str(old.seq)
    polls.assert_awaited_once_with(None, main_cursor, include_quoted=False)
    deliver.assert_not_awaited()

    already_sent = mock_muse.inject_proactive_message("Already routed", session_id=MOCK_SIDE)
    await store.mark_event_handled(f"session:{MOCK_SIDE}:seq:{already_sent.seq}", origin_channel="qq")
    new = mock_muse.inject_proactive_message("New side update", session_id=MOCK_SIDE)
    report = await watcher.poll_now()
    assert report["ok"] and report["watched_sessions"] == 2 and report["forwarded"] == 1
    assert polls.await_args_list[1:] == [
        call(None, main_cursor, include_quoted=False),
        call(MOCK_SIDE, old.seq, include_quoted=False),
    ]
    assert await store.get_kv(SIDE_CURSOR) == str(new.seq)
    assert await store.is_event_handled(f"session:{MOCK_SIDE}:seq:{new.seq}")
    assert (await watcher.poll_now())["forwarded"] == 0
    assert deliver.await_count == 2
    deliver.assert_has_awaits([call(first, new), call(second, new)], any_order=True)
    watcher.on_proactive_message.assert_not_awaited()


async def test_deleted_side_chat_leaves_other_chats_and_approvals_running(
    mock_muse, store, caplog, monkeypatch
):
    healthy = await bind(store, MOCK_SIDE, "100")
    deliver = AsyncMock()
    watcher = make_watcher(
        mock_muse, store, should_watch_bound_sessions=lambda: True, on_bound_session_message=deliver
    )
    await watcher.poll_once()

    deleted = await bind(store, "deleted", "200")
    await store.set_kv("muse:session_last_seq:deleted", "0")
    monkeypatch.setattr(store, "list_bindings", AsyncMock(return_value=[deleted, healthy]))
    main = mock_muse.inject_proactive_message("Main update")
    side = mock_muse.inject_proactive_message("Side update", session_id=MOCK_SIDE)
    approval = mock_muse.enqueue_approval("确认", "审批详情")

    report = await watcher.poll_now()

    assert report["ok"] and report["watched_sessions"] == 3 and report["forwarded"] == 2
    assert "skipped side chat 'deleted' (MuseGatewayError)" in caplog.text
    watcher.on_proactive_message.assert_awaited_once_with(main)
    deliver.assert_awaited_once_with(healthy, side)
    watcher.on_approval.assert_awaited_once_with(approval)


async def test_disabled_push_consumes_events_in_both_chats_without_replay(mock_muse, store):
    binding = await bind(store, MOCK_SIDE, "100")
    deliver = AsyncMock()
    enabled = False
    watcher = make_watcher(
        mock_muse,
        store,
        should_watch_bound_sessions=lambda: True,
        on_bound_session_message=deliver,
        is_push_enabled=lambda: enabled,
    )
    await watcher.poll_once()
    suppressed_main = mock_muse.inject_proactive_message("Muted main update")
    suppressed_side = mock_muse.inject_proactive_message("Muted side update", session_id=MOCK_SIDE)
    approval = mock_muse.enqueue_approval("确认", "推送关闭时仍有审批")

    assert (await watcher.poll_now())["forwarded"] == 0
    assert await store.get_kv(MAIN_CURSOR) == str(suppressed_main.seq)
    assert await store.get_kv(SIDE_CURSOR) == str(suppressed_side.seq)
    assert await store.is_event_handled(f"main:seq:{suppressed_main.seq}")
    assert await store.is_event_handled(f"session:{MOCK_SIDE}:seq:{suppressed_side.seq}")
    watcher.on_proactive_message.assert_not_awaited()
    deliver.assert_not_awaited()
    watcher.on_approval.assert_awaited_once_with(approval)

    enabled = True
    main = mock_muse.inject_proactive_message("New main update")
    side = mock_muse.inject_proactive_message("New side update", session_id=MOCK_SIDE)
    assert (await watcher.poll_now())["forwarded"] == 2
    watcher.on_proactive_message.assert_awaited_once_with(main)
    deliver.assert_awaited_once_with(binding, side)


@pytest.mark.parametrize(
    ("failing_session", "error", "expected"),
    [
        (None, MuseGatewayError("offline"), "MuseGatewayError: offline"),
        (MOCK_SIDE, MuseAuthError("Cookie expired"), "Cookie expired"),
    ],
)
async def test_poll_now_reports_attempt_time_and_error(
    mock_muse, store, monkeypatch, failing_session, error, expected
):
    await bind(store, MOCK_SIDE, "100")
    await store.set_kv(SIDE_CURSOR, "0")
    original_poll = mock_muse.poll_session_events

    async def poll(session_id, after_seq, *, include_quoted=True):
        if session_id == failing_session:
            raise error
        return await original_poll(session_id, after_seq, include_quoted=include_quoted)

    monkeypatch.setattr(mock_muse, "poll_session_events", poll)
    watcher = make_watcher(
        mock_muse,
        store,
        should_watch_bound_sessions=lambda: True,
        on_bound_session_message=AsyncMock(),
    )
    assert watcher.last_poll_at is None
    result = await watcher.poll_now()
    assert not result["ok"] and result["error"] == expected and result["forwarded"] == 0
    assert result["watched_sessions"] == (1 if failing_session is None else 2)
    timestamp = datetime.fromisoformat(result["last_poll_at"])
    assert timestamp == watcher.last_poll_at and timestamp.tzinfo is UTC
    if isinstance(error, MuseAuthError):
        watcher.on_auth_error.assert_awaited_once_with(expected)
    else:
        watcher.on_auth_error.assert_not_awaited()


async def test_wake_interrupts_auth_backoff(mock_muse, store, monkeypatch):
    original_poll = mock_muse.poll_session_events
    monkeypatch.setattr(
        mock_muse, "poll_session_events", AsyncMock(side_effect=MuseAuthError("Cookie expired"))
    )
    sleeping = asyncio.Event()
    delivered = asyncio.Event()

    async def notify(_):
        delivered.set()

    deliver = AsyncMock(side_effect=notify)
    watcher = make_watcher(mock_muse, store, on_proactive_message=deliver, poll_interval=10)
    original_wait = watcher._wake_event.wait

    async def observe_wait():
        sleeping.set()
        return await original_wait()

    monkeypatch.setattr(watcher._wake_event, "wait", observe_wait)
    await watcher.start()
    try:
        await asyncio.wait_for(sleeping.wait(), timeout=2)
        assert watcher._failures == 1 and watcher._auth_alerted
        monkeypatch.setattr(mock_muse, "poll_session_events", original_poll)
        new = mock_muse.inject_proactive_message("Forward immediately after cookie update")

        watcher.wake()

        assert watcher._failures == 0 and not watcher._auth_alerted
        await asyncio.wait_for(delivered.wait(), timeout=2)
        deliver.assert_awaited_once_with(new)
        assert not watcher._wake_event.is_set()
    finally:
        await watcher.stop()


async def test_stop_during_wake_does_not_leave_a_watcher_running(mock_muse, store, monkeypatch):
    watcher = make_watcher(mock_muse, store, poll_interval=60)
    waiting = asyncio.Event()
    wait = watcher._wake_event.wait

    async def observe_wait():
        waiting.set()
        return await wait()

    monkeypatch.setattr(watcher._wake_event, "wait", observe_wait)
    await watcher.start()
    worker = watcher._task
    async with asyncio.timeout(2):
        await waiting.wait()
    # The same settings update can wake the watcher and remove its last assignment.
    watcher.wake()
    stop = asyncio.create_task(watcher.stop())
    try:
        done, _ = await asyncio.wait({stop}, timeout=2)
        assert stop in done, "stop lost the cancellation while waking up"
        await stop
        assert worker.done() and watcher._task is None
    finally:
        if not stop.done():
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)


async def test_poll_now_delta_excludes_forwarding_from_an_in_progress_poll(mock_muse, store):
    dispatch_started = asyncio.Event()
    release_dispatch = asyncio.Event()

    async def deliver(_):
        dispatch_started.set()
        await release_dispatch.wait()

    watcher = make_watcher(mock_muse, store, on_proactive_message=deliver)
    await watcher.poll_once()
    mock_muse.inject_proactive_message("Forwarded by the background poll")

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(watcher.poll_once())
        await asyncio.wait_for(dispatch_started.wait(), timeout=2)
        manual = tasks.create_task(watcher.poll_now())
        await asyncio.sleep(0)
        assert not manual.done()
        release_dispatch.set()

    assert watcher.forwarded_count == 1
    assert manual.result() == {
        "ok": True,
        "forwarded": 0,
        "watched_sessions": 1,
        "last_poll_at": watcher.last_poll_at.isoformat(),
        "error": None,
    }
