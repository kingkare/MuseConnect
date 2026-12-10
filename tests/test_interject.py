from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from muse_connect.channels.base import ChannelRegistry
from muse_connect.core.router import MessageRouter
from muse_connect.core.settings_manager import RuntimeSettingsManager
from muse_connect.main import _WatcherGateway
from muse_connect.models import (
    IM_CHANNELS,
    Attachment,
    ChannelType,
    ChatScope,
    MuseMessage,
    SessionBinding,
)
from muse_connect.muse.base import MuseGatewayError
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.muse.watcher import MuseWatcher
from muse_connect.store import StateStore
from muse_connect.web.app import AppContext, create_app
from tests.test_router import FakeChannel, FakeSTT, handled, inbound, isolated_settings

_HEADERS = {"Authorization": "Bearer interject-test"}


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[AppContext]:
    settings = isolated_settings(
        tmp_path,
        ADMIN_TOKEN="interject-test",
        MUSE_INTERJECT_ENABLED=True,
        **{f"{channel.value.upper()}_ADMIN_USERS": "10" for channel in IM_CHANNELS},
    )
    settings.ensure_dirs()
    muse = MockMuseGateway(settings)
    store = StateStore(settings.db_path)
    await store.initialize()
    channels = ChannelRegistry()
    for channel in IM_CHANNELS:
        channels.register(FakeChannel(channel))
    router = MessageRouter(settings, muse, store, channels)
    watcher = MuseWatcher(
        _WatcherGateway(router),
        store,
        on_proactive_message=AsyncMock(),
        on_approval=AsyncMock(),
        on_auth_error=AsyncMock(),
        should_watch_bound_sessions=lambda: True,
        on_bound_session_message=AsyncMock(),
    )
    try:
        yield AppContext(settings, store, muse, channels, router, watcher)
    finally:
        await store.close()


def pause_first_answer(
    context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, asyncio.Event]:
    ready, release = asyncio.Event(), asyncio.Event()
    answer = context.muse._answer

    async def paused(sid: str | None, prompt: MuseMessage, previous: str) -> MuseMessage:
        reply = await answer(sid, prompt, previous)
        if prompt.text == "first":
            ready.set()
            await release.wait()
        return reply

    monkeypatch.setattr(context.muse, "_answer", paused)
    return ready, release


@pytest.mark.parametrize("channel", IM_CHANNELS)
async def test_im_interjection_joins_turn_and_watcher_only_forwards_new_pushes(
    context: AppContext, monkeypatch: pytest.MonkeyPatch, channel: ChannelType
) -> None:
    # Exercise both the shared main cursor and a bound side chat in the actual watcher.
    sid = "mock-research" if channel == ChannelType.QQ_BOT else None
    if sid:
        await context.store.upsert_binding(
            SessionBinding(
                conversation_key=f"{channel.value}:private:10",
                channel=channel,
                chat_id="10",
                scope=ChatScope.PRIVATE,
                muse_session_id=sid,
            )
        )
    await context.watcher.poll_once()
    initial = (await context.muse.get_history(sid))[-1].seq
    ready, release = pause_first_answer(context, monkeypatch)
    adapter = context.channels.get(channel)
    acknowledge = AsyncMock()
    monkeypatch.setattr(adapter, "set_reaction", acknowledge)

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(context.router.handle_inbound(inbound("first", channel=channel)))
        await ready.wait()
        await context.router.handle_inbound(
            inbound("second", channel=channel, message_id="second-message")
        )
        assert not first.done() and not adapter.sent
        assert len(adapter.progress) == 1
        assert acknowledge.await_count == (3 if channel == ChannelType.TELEGRAM else 0)
        await context.watcher.poll_once()
        assert context.watcher.forwarded_count == 0 and await handled(context.store) == {}
        release.set()

    assert "收到：first" in adapter.edits[-1][2] and "收到：second" in adapter.edits[-1][2]
    events = [m for m in await context.muse.get_history(sid) if m.seq > initial]
    assert [m.text for m in events if m.role == "user"] == ["first", "second"]
    assert len([m for m in events if m.role == "assistant" and not m.is_commentary]) == 2
    activities = [
        event for event in await context.store.list_activities() if event.title == "已插话"
    ]
    assert len(activities) == 1 and activities[0].detail == "" and activities[0].metadata == {}
    await context.watcher.poll_once()
    assert context.watcher.forwarded_count == 0
    prefix = f"session:{sid}" if sid else "main"
    assert await handled(context.store) == {
        f"{prefix}:seq:{m.seq}": channel.value for m in events if m.role == "assistant"
    }
    context.muse.inject_proactive_message("new push", session_id=sid)
    assert (await context.watcher.poll_now())["forwarded"] == 1


async def test_interjection_prepares_voice_quote_and_files_once(
    context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, release = pause_first_answer(context, monkeypatch)
    stt = FakeSTT(context.settings)
    context.router.stt = stt
    path = context.settings.media_dir / "voice.wav"
    document = Attachment(kind="file", filename="notes.pdf")

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(context.router.handle_inbound(inbound("first")))
        await ready.wait()
        await context.router.handle_inbound(
            inbound(
                "补充",
                attachments=[Attachment(kind="voice", local_path=str(path)), document],
                is_voice_input=True,
                reply_to_text="原始内容",
                reply_to_sender="Muse",
            )
        )
        assert not first.done()
        latest = (await context.muse.get_history())[-1]
        assert latest.role == "user" and latest.attachments == [document]
        assert latest.text == "[引用 Muse]: 原始内容\n\n补充\n[语音转写] 语音内容"
        release.set()

    assert stt.calls == [path]


@pytest.mark.parametrize("enable", [True, False])
async def test_queued_fallback_after_settle_or_hot_disable(
    context: AppContext, monkeypatch: pytest.MonkeyPatch, enable: bool
) -> None:
    adapter = context.channels.get(ChannelType.QQ)
    ready, release, attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stt = FakeSTT(context.settings)
    context.router.stt = stt
    voice_path = context.settings.media_dir / "follow-up.wav"
    interject = AsyncMock(wraps=context.muse.interject)
    monkeypatch.setattr(context.muse, "interject", interject)
    edit = adapter.edit_progress
    route = context.router._route_message

    async def hold_delivery(*args, **kwargs):
        if args[2].startswith("我在"):
            ready.set()
            await release.wait()
        return await edit(*args, **kwargs)

    async def observe_route(*args, **kwargs):
        if args[1].text == "second":
            attempted.set()
        return await route(*args, **kwargs)

    monkeypatch.setattr(context.router, "_route_message", observe_route)
    if enable:
        # The gateway is settled even though the conversation lock is held by delivery.
        monkeypatch.setattr(adapter, "edit_progress", hold_delivery)
    else:
        ready, release = pause_first_answer(context, monkeypatch)

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(context.router.handle_inbound(inbound("first")))
        await ready.wait()
        if not enable:
            await RuntimeSettingsManager(context.settings).update(
                context.store, {"muse": {"interject_enabled": False}}
            )
        second = tasks.create_task(
            context.router.handle_inbound(
                inbound(
                    "second",
                    attachments=[Attachment(kind="voice", local_path=str(voice_path))],
                    is_voice_input=True,
                )
            )
        )
        await attempted.wait()
        assert [m.text for m in await context.muse.get_history() if m.role == "user"] == ["first"]
        assert not first.done() and not second.done()
        release.set()

    assert interject.await_count == int(enable)
    users = [m.text for m in await context.muse.get_history() if m.role == "user"]
    assert users == ["first", "second\n[语音转写] 语音内容"] and len(adapter.progress) == 2
    assert stt.calls == [voice_path]
    assert all(event.title != "已插话" for event in await context.store.list_activities())


@pytest.mark.parametrize(
    ("text", "raw", "sid"),
    [
        ("/new fresh", {}, "new"),
        ("/thread mock-research", {}, "mock-research"),
        ("/main", {}, None),
        ("/pick 1", {"callback_query": {}}, None),
    ],
)
async def test_commands_keep_their_existing_route_during_a_turn(
    context: AppContext, monkeypatch: pytest.MonkeyPatch, text: str, raw: dict, sid: str | None
) -> None:
    ready, release = pause_first_answer(context, monkeypatch)
    interject = AsyncMock(wraps=context.muse.interject)
    monkeypatch.setattr(context.muse, "interject", interject)
    context.router._chat_choices["qq:private:10"] = ["picked"]
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        tasks.create_task(context.router.handle_inbound(inbound("first")))
        await ready.wait()
        command = tasks.create_task(context.router.handle_inbound(inbound(text, raw=raw)))
        await asyncio.sleep(0)
        assert not command.done()
        release.set()

    interject.assert_not_awaited()
    binding = await context.store.get_binding("qq:private:10")
    assert binding.muse_session_id == sid or (
        sid == "new" and binding.muse_session_title == "fresh"
    )
    assert [m.text for m in await context.muse.get_history() if m.role == "user"] == (
        ["first", "picked"] if text.startswith("/pick") else ["first"]
    )


async def test_interjection_error_reports_failure_without_a_queued_resend(
    context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, release = pause_first_answer(context, monkeypatch)
    interject = AsyncMock(side_effect=MuseGatewayError("write failed"))
    monkeypatch.setattr(context.muse, "interject", interject)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        tasks.create_task(context.router.handle_inbound(inbound("first")))
        await ready.wait()
        await context.router.handle_inbound(inbound("second"))
        adapter = context.channels.get(ChannelType.QQ)
        assert "Muse 请求失败" in adapter.sent[-1].text
        release.set()
    interject.assert_awaited_once_with("second", session_id=None, attachments=None)
    assert [m.text for m in await context.muse.get_history() if m.role == "user"] == ["first"]


async def test_web_followup_does_not_join_a_compat_turn_on_the_same_session(
    context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, release = pause_first_answer(context, monkeypatch)
    checked = asyncio.Event()
    interject = context.muse.interject

    async def observe(text, **kwargs):
        accepted = await interject(text, **kwargs)
        checked.set()
        return accepted

    monkeypatch.setattr(context.muse, "interject", observe)
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        # Compat uses the same router entry point with interject left at its default.
        first = tasks.create_task(context.router.send_from_web("first"))
        await ready.wait()
        second = tasks.create_task(context.router.send_from_web("second", interject=True))
        await checked.wait()
        assert [m.text for m in await context.muse.get_history() if m.role == "user"] == ["first"]
        assert not second.done()
        release.set()

    assert "收到：second" not in first.result().text
    assert "收到：second" in second.result().text and not second.result().interjected


async def test_web_interjection_returns_empty_ack_and_acp_queues_its_own_reply(
    context: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(context)
    ready, release = pause_first_answer(context, monkeypatch)
    acp_sending = asyncio.Event()
    send = context.muse.send_message

    async def observe(text, **kwargs):
        if text == "ACP request":
            acp_sending.set()
        return await send(text, **kwargs)

    monkeypatch.setattr(context.muse, "send_message", observe)
    sid = "mock-research"
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_HEADERS
        ) as client,
        asyncio.timeout(2),
        asyncio.TaskGroup() as tasks,
    ):
        first = tasks.create_task(
            client.post("/api/chat/send", json={"text": "first", "session_id": sid})
        )
        await ready.wait()
        acp = tasks.create_task(
            client.post(f"/api/acp/sessions/{sid}/prompt", json={"text": "ACP request"})
        )
        await acp_sending.wait()
        second = await client.post(
            "/api/chat/send", data={"session_id": sid}, files={"files": ("notes.txt", b"notes")}
        )
        assert second.status_code == 200, second.text
        assert second.json() == {
            "interjected": True,
            "reply": {
                "session_id": sid,
                "text": "",
                "messages": [],
                "attachments": [],
                "choices": [],
                "commentaries": [],
                "last_seq": 0,
                "timed_out": False,
                "interjected": True,
            },
        }
        assert not first.done() and not acp.done()
        release.set()

    response = first.result()
    assert response.status_code == 200 and response.json()["interjected"] is False
    assert len(response.json()["reply"]["messages"]) == 2
    assert "收到：first" in response.json()["reply"]["text"]
    assert "notes.txt" in response.json()["reply"]["text"]
    assert "ACP request" not in response.json()["reply"]["text"]
    assert acp.result().status_code == 200
    acp_reply = acp.result().json()["reply"]
    assert "收到：ACP request" in acp_reply["text"] and "interjected" not in acp_reply
    users = [m for m in await context.muse.get_history(sid) if m.role == "user"]
    assert [m.text for m in users] == ["first", "", "ACP request"]
    assert [file.filename for file in users[1].attachments] == ["notes.txt"]
