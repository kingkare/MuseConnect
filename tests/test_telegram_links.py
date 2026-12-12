"""Issue #4: Muse presentation cards through to the Telegram Bot API."""

from __future__ import annotations

from html import escape

import pytest

from muse_connect.main import build_runtime
from muse_connect.muse import gateway
from muse_connect.muse.gateway import MuseGateway
from tests.test_muse import chat_event
from tests.test_muse import settings as settings
from tests.test_muse import wire as wire
from tests.test_telegram_native import _message, _visible
from tests.test_telegram_native import bot as bot

URL = "https://example.com/_docs_/read_(me)?q=a%26b&lang=zh#page"


def card(seq, url=URL, *, role="assistant", kind="external_link", target=""):
    return {
        "event_name": "delta.presentation",
        "seq": seq,
        "reply_to_message_id": target,
        "payload": {
            "role": role,
            "message_id": f"card-{seq}",
            "kind": kind,
            "data": {"url": url},
            "display_text": "卡片标题",
            "fallback_text": "[备用文本](https://other.example/)",
        },
    }


async def test_link_history_and_poll_preserve_urls_and_filter_other_cards(settings, wire):
    client = MuseGateway(settings)
    history = wire.histories[None] = [
        chat_event(1, "user", "发给我"),
        card(2, "  http://example.com/  "),
        card(3, target="msg-1"),
        card(4, role="user"),
        card(5, role="system"),
        card(6, kind="internal_link_action_card"),
        card(7) | {"role": "user"},
        card(8) | {"payload": {"kind": "external_link", "data": []}},
    ]
    for url in (
        None,
        {},
        12,
        "",
        "//example.com",
        "javascript:alert(1)",
        "file:///tmp/foo",
        "https:///no-host",
        "http://[bad",
        "https://example.org:99999/",
        "https://user:pw@example.com/",
        "https://exam ple.com",
        "https://example.org/a\nb",
        "https://example.org/\\redirect",
        'https://example.org/"><a>',
    ):
        history.append(card(len(history) + 1, url))
    assert [m.text for m in await client.get_history(limit=50)] == [
        "发给我",
        "http://example.com/",
        URL,
    ]
    polled = await client.poll_session_events(None, 1)
    assert [(m.seq, m.text) for m in polled.messages] == [(2, "http://example.com/"), (3, URL)]
    assert polled.safe_cursor == len(history) and not polled.has_in_flight
    assert [m.seq for m in await client.poll_main_events(1)] == [2]
    wire.download_file.assert_not_called()
    await client.close()


@pytest.fixture
async def telegram(bot, wire, monkeypatch):
    adapter, api, config = bot
    config.muse_connect_mock = False
    config.muse_reply_quiet_sec = 0
    config.muse_reply_timeout_sec = 2
    config.muse_media_quiet_sec = 15
    config.telegram_admin_users = "20,22"
    config.proactive_push_enabled = True
    config.proactive_push_targets = "telegram"
    config.proactive_push_routes = ""
    monkeypatch.setattr(gateway, "_POLL_INTERVAL", 0.01)
    wire.responses["egress.approvals"] = {"pending_approvals": []}
    wire.histories[None] = []
    context = build_runtime(config).state.context
    await context.store.initialize()
    context.channels.register(adapter)
    adapter.set_inbound_handler(context.router.handle_inbound)
    try:
        await adapter._identify()
        await context.watcher.poll_once()
        yield adapter, api, context
    finally:
        await adapter.stop()
        await context.muse.close()
        await context.store.close()


async def ask(adapter, wire, *, body="请看这里：", with_card=False, topic=False):
    sid = "side" if topic else None
    history = wire.histories[sid] = []
    events = [chat_event(1, "user", "发个链接")]
    if body:
        events.append(chat_event(2, text=body, reply_to_message_id="msg-1"))
    if with_card:
        events.append(card(3, target="msg-2" if body else ""))
    wire._open.side_effect = lambda *_a, **_kw: history.extend(events)
    if topic:
        wire.responses.update({"session.start": {"session_id": sid}, "session.rename": {}})
        await adapter._handle_message(_message("@NativeMuse 发个链接", chat_id=-100, thread=17))
    else:
        await adapter._handle_message(_message("发个链接"))
    assert wire._open.call_args.kwargs["body"].get("session_id") == sid
    return history


@pytest.mark.parametrize("body", ["", "请看这里："])
async def test_telegram_receives_link_once_with_or_without_text(telegram, wire, body):
    adapter, api, context = telegram
    await ask(adapter, wire, body=body, with_card=True)
    final = api.payloads("editMessageText")[-1]
    assert final["chat_id"] == 20
    assert final["parse_mode"] == "HTML" and f'href="{escape(URL)}"' in final["text"]
    assert _visible(final["text"]) == "\n\n".join(filter(None, (body, URL)))
    assert api.payloads("setMessageReaction")[-1]["reaction"][0]["emoji"] == "👍"
    await context.watcher.poll_once()
    assert len(api.payloads("sendMessage")) == 1  # Only the placeholder edited above.
    assert await context.store.is_event_handled("main:seq:3")


async def test_link_quoting_a_widget_only_parent_is_a_complete_reply(settings, wire):
    client = MuseGateway(settings)
    wire.histories[None] = []
    wire._open.side_effect = lambda *_a, **_kw: wire.histories[None].extend(
        [
            chat_event(1, "user", "链接"),
            chat_event(2, text="[[hatch_widget:link]]", reply_to_message_id="msg-1"),
            card(3, target="msg-2"),
        ]
    )
    reply = await client.send_message("链接")
    assert reply.text == URL and not reply.timed_out and reply.last_seq == 3
    await client.close()


@pytest.mark.parametrize("target", ["", "msg-2"])
async def test_late_link_returns_only_to_requester_even_with_push_off(telegram, wire, target):
    adapter, api, context = telegram
    await context.router.push_manager.update(
        context.store, {"enabled": False, "forward_mode": "proactive_only"}
    )
    history = await ask(adapter, wire)
    assert api.payloads("editMessageText")[-1]["text"] == "请看这里："
    history.extend([card(3, target=target), chat_event(4, text="普通推送")])
    await context.watcher.poll_once()
    await context.watcher.poll_once()
    assert [(m["chat_id"], _visible(m["text"])) for m in api.payloads("sendMessage")[1:]] == [
        (20, URL)
    ]
    assert wire._open.call_count == 1


async def test_late_link_is_private_while_proactive_push_keeps_its_audience(telegram, wire):
    adapter, api, context = telegram
    context.settings.telegram_parse_mode = "plain"
    history = await ask(adapter, wire)
    history.extend(
        [
            card(3, target="msg-2"),
            chat_event(4, text="普通消息"),
            card(5, "https://example.org/reminder", target="card-5"),
        ]
    )
    await context.watcher.poll_once()
    sent = api.payloads("sendMessage")[1:]
    assert all("parse_mode" not in item for item in sent)
    assert [(item["chat_id"], item["text"]) for item in sent] == [
        (20, URL),
        (20, "普通消息"),
        (22, "普通消息"),
        (20, "https://example.org/reminder"),
        (22, "https://example.org/reminder"),
    ]


async def test_late_links_follow_reply_ids_across_turns_but_not_unrelated_cards(telegram, wire):
    adapter, api, context = telegram
    await context.router.push_manager.update(context.store, {"enabled": False})
    history = await ask(adapter, wire)
    history.extend(
        [
            chat_event(3, "user", "网页上的另一个问题"),
            card(4, "https://example.org/unrelated"),
            card(5, "https://example.org/web", target="msg-3"),
            card(6, target="msg-2"),
        ]
    )
    await context.watcher.poll_once()
    assert [_visible(m["text"]) for m in api.payloads("sendMessage")[1:]] == [URL]


async def test_late_link_keeps_topic_across_telegram_reconnect(telegram, wire):
    adapter, api, context = telegram
    await context.router.push_manager.update(
        context.store, {"enabled": False, "watch_bound_sessions": False}
    )
    history = await ask(adapter, wire, topic=True)
    history.append(card(3, target="msg-2"))
    adapter._connected = False
    await context.watcher.poll_once()
    assert len(api.payloads("sendMessage")) == 1
    adapter._connected = True
    await context.watcher.poll_once()
    await context.watcher.poll_once()
    [sent] = api.payloads("sendMessage")[1:]
    assert (sent["chat_id"], sent["message_thread_id"], _visible(sent["text"])) == (-100, 17, URL)
