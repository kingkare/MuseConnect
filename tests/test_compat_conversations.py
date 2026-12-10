from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import httpx
import pytest

from muse_connect.acp.transport import delete_muse_thread
from muse_connect.compat import engine
from muse_connect.compat.sessions import CompatSessions
from muse_connect.models import MuseReply, utc_now
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.proxy import ProxyRequiredError
from tests.test_compat_api import (
    _ADMIN_HEADERS,
    _ANSWER,
    _CHAT,
    _MESSAGES,
    _RESPONSES,
    _STATUS,
    Harness,
    _body,
    _events,
    _message,
)
from tests.test_compat_api import runtime as runtime

_CONVERSATIONS = "/v1/conversations"
_OTHER = {"Authorization": "Bearer fixture-api-two"}


def test_logical_id_binds_across_protocols_models_and_prompt_edits(runtime: Harness) -> None:
    client = runtime.client
    first_user = _message("first")
    one = client.post(_CHAT, json=_body(messages=[first_user]))
    sid, logical_id = one.headers["x-muse-session-id"], one.json()["conversation_id"]
    two = client.post(
        _RESPONSES,
        json=_body(
            _RESPONSES,
            model="alternate-alias",
            input=[first_user, _message(_ANSWER, "assistant"), _message("continued")],
            conversation_id=logical_id,
        ),
    )
    assert two.is_success, two.text
    assert two.headers["x-muse-session-id"] == sid
    assert runtime.sent[-1][0] == "user:\ncontinued"
    three = client.post(
        _MESSAGES,
        json=_body(
            _MESSAGES,
            model="claude-haiku-sample",
            system="updated constraints",
            stream=True,
            messages=[_message("thin follow-up")],
            metadata={"conversation_id": logical_id},
        ),
    )
    assert three.headers["x-muse-session-id"] == sid and three.headers["x-muse-mode"] == "side"
    assert _events(three)[-1][1]["conversation_id"] == logical_id
    assert runtime.sent[-1][0] == "system:\nupdated constraints\n\nuser:\nthin follow-up"
    four = client.post(
        _CHAT,
        headers={"X-Muse-Conversation": logical_id},
        json=_body(messages=[_message("edited old message"), _message("current message")]),
    )
    assert four.is_success and four.headers["x-muse-session-id"] == sid
    assert "edited old message" in runtime.sent[-1][0]
    assert len(runtime.ledger()) == 1
    assert client.get(f"{_CONVERSATIONS}/{logical_id}").json()["turns"] == 4


def test_conversation_crud_identity_mode_and_privacy(runtime: Harness) -> None:
    client = runtime.client
    generated = client.post(_CONVERSATIONS).json()
    assert re.fullmatch(r"conv_[a-f0-9]{32}", generated["id"])
    assert generated["turns"] == 0 and generated["session_id"] in runtime.muse_ids()
    logical_id = "case_42:today@team.alpha"
    response = client.post(
        _CONVERSATIONS,
        json={"conversation_id": logical_id, "mode": "ephemeral", "title": "研发排程"},
    )
    assert response.is_success, response.text
    row = response.json()
    sid = row["session_id"]
    assert row == {
        "id": logical_id,
        "object": "conversation",
        "mode": "side",
        "session_id": sid,
        "created_at": row["created_at"],
        "last_used_at": row["created_at"],
        "expires_at": row["created_at"] + 72 * 3600,
        "turns": 0,
    }
    assert client.post(_CONVERSATIONS, json={"conversation_id": logical_id}).json() == row
    assert sid in runtime.muse_ids()
    url = f"{_CONVERSATIONS}/{logical_id}"
    assert client.get(url, headers=_OTHER).status_code == 404
    assert client.delete(url, headers=_OTHER).status_code == 404
    assert client.get(_CONVERSATIONS, headers=_OTHER).json()["data"] == []
    assert {item["id"] for item in client.get(_CONVERSATIONS).json()["data"]} == {
        logical_id,
        generated["id"],
    }
    assert client.get(url).json() == row
    conflict = client.post(_CHAT, json=_body(model="muse-main", conversation_id=logical_id))
    assert (
        conflict.status_code == 400
        and conflict.json()["error"]["code"] == "conversation_mode_conflict"
    )
    request = client.post(_CHAT, json=_body(model="muse-ephemeral", conversation_id=logical_id))
    assert request.is_success and request.headers["x-muse-session-id"] == sid
    assert client.get(url).json()["turns"] == 1
    assert (
        client.post(_CHAT, json=_body(conversation_id=logical_id), headers=_OTHER).headers[
            "x-muse-session-id"
        ]
        != sid
    )
    assert client.delete(url).json() == {
        "id": logical_id,
        "object": "conversation",
        "deleted": True,
    }
    assert sid not in runtime.muse_ids() and client.get(url).status_code == 404
    assert client.get(url, headers=_OTHER).is_success


def test_main_mode_remains_bound_across_default_changes(runtime: Harness) -> None:
    client = runtime.client
    body = _body(conversation_id="main-chat", model="muse-main")
    first = client.post(_CHAT, json=body)
    assert first.headers["x-muse-session-id"] == ""
    second = client.post(_CHAT, json=body | {"model": "different-provider"})
    assert second.headers["x-muse-mode"] == "main" and second.headers["x-muse-session-id"] == ""
    denied = client.post(_CHAT, json=body, headers={"X-Muse-Mode": "side"})
    assert (
        denied.status_code == 400 and denied.json()["error"]["code"] == "conversation_mode_conflict"
    )
    assert client.delete(_CONVERSATIONS + "/main-chat").is_success
    assert None in runtime.muse_ids()


def test_conversation_expiry_and_zero_idle_ttl(runtime: Harness) -> None:
    client = runtime.client
    body = _body(conversation_id="sleeping")
    first = client.post(_CHAT, json=body)
    sid = first.headers["x-muse-session-id"]
    key = runtime.entry_key(first)
    index = runtime.ledger()
    index[key]["last_used_at"] = (utc_now() - timedelta(hours=73)).isoformat()
    runtime.save_ledger(index)
    assert client.get(_CONVERSATIONS + "/sleeping").status_code == 404
    assert client.get(_CONVERSATIONS).json()["data"] == []
    second = client.post(_CHAT, json=body)
    assert (
        second.json()["conversation_id"] == "sleeping"
        and second.headers["x-muse-session-id"] != sid
    )
    assert second.headers["x-muse-rebuilt"] == "1"
    assert sid not in runtime.muse_ids()
    assert client.put("/api/settings", json={"api": {"side_idle_hours": 0}}).is_success
    index = runtime.ledger()
    index[key]["last_used_at"] = (utc_now() - timedelta(days=999)).isoformat()
    runtime.save_ledger(index)
    assert client.get(_CONVERSATIONS + "/sleeping").json()["expires_at"] is None
    third = client.post(_CHAT, json=body)
    assert third.headers["x-muse-session-id"] == second.headers["x-muse-session-id"]


def test_original_fingerprint_claims_the_pre_v2_index_record(runtime: Harness) -> None:
    client = runtime.client
    first = client.post(_CHAT, json=_body())
    legacy_key = first.json()["conversation_id"].removeprefix("conv_")
    (row,) = runtime.ledger().values()
    for field in ("conversation_id", "owner", "rebuilds", "expires_at"):
        del row[field]
    runtime.save_ledger({legacy_key: row | {"conversation_key": legacy_key}})
    next_turn = client.post(
        _CHAT,
        json=_body(
            messages=[_message("首条请求"), _message(_ANSWER, "assistant"), _message("old client")]
        ),
    )
    assert (
        next_turn.is_success
        and next_turn.headers["x-muse-session-id"] == first.headers["x-muse-session-id"]
    )
    assert next_turn.json()["conversation_id"] == first.json()["conversation_id"]
    assert runtime.sent[-1][0] == "user:\nold client" and legacy_key not in runtime.ledger()


@pytest.mark.parametrize("invalid", ["", "a" * 129, "with space", "中文", 37])
def test_invalid_conversation_identifier_has_request_error(runtime: Harness, invalid: Any) -> None:
    response = runtime.client.post(_CHAT, json=_body(conversation_id=invalid))
    assert (
        response.status_code == 400
        and response.json()["error"]["code"] == "invalid_conversation_id"
    )
    assert not runtime.sent


def test_conversations_toggle_preserves_plain_chat(runtime: Harness) -> None:
    client = runtime.client
    assert client.put("/api/settings", json={"api": {"conversations_enabled": False}}).is_success
    for response in (
        client.get(_CONVERSATIONS),
        client.post(_CONVERSATIONS),
        client.get(_CONVERSATIONS + "/x"),
        client.delete(_CONVERSATIONS + "/x"),
        client.post(_CHAT, json=_body(conversation_id="x")),
        client.post(_MESSAGES, json=_body(_MESSAGES, metadata={"conversation_id": "x"})),
    ):
        assert (
            response.status_code == 404 and "会话接口未启用" in response.json()["error"]["message"]
        )
    first = client.post(_CHAT, json=_body())
    assert first.is_success and "conversation_id" not in first.json()
    assert re.fullmatch(r"[a-f0-9]{32}", first.headers["x-muse-conversation"])
    assert client.put("/api/settings", json={"api": {"conversations_enabled": True}}).is_success
    second = client.post(
        _CHAT,
        json=_body(
            messages=[_message("首条请求"), _message(_ANSWER, "assistant"), _message("resume")]
        ),
    )
    assert second.headers["x-muse-session-id"] == first.headers["x-muse-session-id"]
    assert second.json()["conversation_id"] == second.headers["x-muse-conversation"]


@pytest.mark.parametrize("stream", [True, False])
def test_thin_client_rebuilds_an_upstream_deleted_side_once(runtime: Harness, stream: bool) -> None:
    client = runtime.client
    first = client.post(_CHAT, json=_body(conversation_id="thin"))
    sid = first.headers["x-muse-session-id"]
    client.portal.call(delete_muse_thread, runtime.context.muse, sid)
    response = client.post(
        _CHAT,
        json=_body(conversation_id="thin", stream=stream, messages=[_message("only new text")]),
    )
    assert response.is_success
    assert response.headers["x-muse-rebuilt"] == response.headers["x-muse-context-lost"] == "1"
    assert (
        response.headers["x-muse-conversation"] == "thin"
        and response.headers["x-muse-session-id"] != sid
    )
    chunk = _events(response)[-2][1] if stream else response.json()
    assert chunk["conversation_id"] == "thin"
    assert runtime.sent[-1][0] == "user:\nonly new text" and len(runtime.sent) == 2
    record = runtime.ledger()[runtime.entry_key(response)]
    assert record["rebuilds"] == 1 and record["turns"] == 2


def test_send_rejecting_thread_replays_complete_request_only_on_a_new_side(
    runtime: Harness,
) -> None:
    client = runtime.client
    messages = [_message("system constraints", "system"), _message("initial")]
    one = client.post(_CHAT, json=_body(conversation_id="thread-test", messages=messages))
    runtime.replies.append(MuseGatewayError("Muse 发送消息失败（HTTP 404）。"))
    followup = _body(
        conversation_id="thread-test",
        messages=[*messages, _message(_ANSWER, "assistant"), _message("next prompt")],
    )
    two = client.post(_CHAT, json=followup)
    assert two.is_success and two.headers["x-muse-rebuilt"] == "1"
    old, new = one.headers["x-muse-session-id"], two.headers["x-muse-session-id"]
    assert new != old and old not in runtime.muse_ids()
    assert "x-muse-context-lost" not in two.headers
    assert runtime.sent[1][:2] == ("user:\nnext prompt", old)
    assert runtime.sent[2][1] == new and "system constraints" in runtime.sent[2][0]
    assert runtime.sent[2][0].endswith("user:\nnext prompt")
    assert sum("initial" in text for text, _, _ in runtime.sent) == 2
    runtime.replies.extend([MuseGatewayError("session not found")] * 2)
    failed = client.post(_CHAT, json=followup | {"stream": True})
    assert failed.status_code == 502 and failed.json()["error"]["muse_action"] == "new_session"
    assert len(runtime.sent) == 5


@asynccontextmanager
async def _asgi(runtime: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runtime.client.app),
        base_url="http://testserver",
        headers=_ADMIN_HEADERS,
    ) as client:
        yield client


def test_conversation_waiters_enter_in_fifo_order(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        hold = asyncio.Event()
        queued: asyncio.Queue[None] = asyncio.Queue()
        locks = CompatSessions.locked

        @asynccontextmanager
        async def observed(self, key, timeout):
            queued.put_nowait(None)
            async with locks(self, key, timeout):
                yield

        order = []

        async def send(text, *, session_id, **_kwargs):
            order.append((text, session_id))
            if text.endswith("first"):
                await hold.wait()
            return MuseReply(text=_ANSWER, session_id=session_id)

        monkeypatch.setattr(CompatSessions, "locked", observed)
        monkeypatch.setattr(runtime.context.muse, "send_message", send)
        async with _asgi(runtime) as client, asyncio.timeout(3):
            jobs = []
            try:
                for label in ("first", "second", "third"):
                    jobs.append(
                        asyncio.create_task(
                            client.post(
                                _CHAT,
                                json=_body(conversation_id="serial", messages=[_message(label)]),
                            )
                        )
                    )
                    await queued.get()
                while not order:
                    await asyncio.sleep(0)
                assert [text for text, _ in order] == ["user:\nfirst"]
            finally:
                hold.set()
            replies = await asyncio.gather(*jobs)
        assert all(reply.is_success for reply in replies)
        assert len({sid for _, sid in order}) == 1
        assert [text for text, _ in order] == ["user:\nfirst", "user:\nsecond", "user:\nthird"]

    runtime.client.portal.call(exercise)


def test_lock_timeout_and_global_busy_release_their_slots(
    runtime: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert runtime.client.put(
        "/api/settings", json={"api": {"max_concurrency": 1, "lock_timeout_sec": 1}}
    ).is_success

    async def exercise() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(text, *, session_id, **_kwargs):
            if text.endswith("hold"):
                entered.set()
                await release.wait()
            return MuseReply(text=_ANSWER, session_id=session_id)

        monkeypatch.setattr(runtime.context.muse, "send_message", send)
        pending = _body(conversation_id="held", messages=[_message("hold")])
        async with _asgi(runtime) as client, asyncio.timeout(4):
            first = asyncio.create_task(client.post(_CHAT, json=pending))
            try:
                await entered.wait()
                busy = await client.post(_CHAT, json=_body(conversation_id="distinct", stream=True))
                assert busy.status_code == 429 and busy.headers["retry-after"] == "1"
                assert busy.json()["error"]["type"] == "rate_limit_error"
                assert busy.json()["error"]["code"] == "server_busy"
                waiting = await client.post(_CHAT, json=_body(conversation_id="held"))
                assert (
                    waiting.status_code == 409
                    and waiting.json()["error"]["code"] == "conversation_busy"
                )
                assert waiting.json()["error"]["muse_action"] == "retry"
            finally:
                release.set()
            assert (await first).is_success
            assert (await client.post(_CHAT, json=_body(conversation_id="held"))).is_success
            assert (await client.get(_STATUS)).json()["stats"]["rate_limited_total"] == 1

    runtime.client.portal.call(exercise)


def test_disconnect_while_headers_are_deferred_still_commits_the_turn(
    runtime: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        sid = None

        async def send(text, *, session_id, **_kwargs):
            nonlocal sid
            if not entered.is_set():
                sid = session_id
                entered.set()
                await release.wait()
            return MuseReply(text=_ANSWER, session_id=session_id)

        monkeypatch.setattr(runtime.context.muse, "send_message", send)
        async with _asgi(runtime) as client, asyncio.timeout(3):
            logical = _body(conversation_id="disconnect")
            request = asyncio.create_task(client.post(_CHAT, json=logical | {"stream": True}))
            try:
                await entered.wait()
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            finally:
                release.set()
            second = await client.post(_CHAT, json=logical)
            assert second.is_success and second.headers["x-muse-session-id"] == sid
            assert (await client.get(_CONVERSATIONS + "/disconnect")).json()["turns"] == 2

    runtime.client.portal.call(exercise)


def test_sliding_limit_is_per_key_and_hot_disable_clears_it(
    runtime: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 10.0
    monkeypatch.setattr(engine, "monotonic", lambda: clock)
    client = runtime.client
    assert client.put("/api/settings", json={"api": {"rate_limit_per_min": 2}}).is_success
    assert client.post(_CHAT, json=_body()).is_success
    clock += 10
    assert client.get("/v1/models").is_success
    clock += 45
    over = client.post(_CHAT, json=_body())
    assert over.status_code == 429 and over.headers["retry-after"] == "5"
    assert (
        over.json()["error"]["code"] == "rate_limit_exceeded"
        and over.json()["error"]["muse_action"] == "retry"
    )
    assert client.get("/v1/models", headers=_OTHER).is_success
    clock += 5
    assert client.get("/v1/models").is_success
    assert client.get("/v1/models").status_code == 429
    assert client.put("/api/settings", json={"api": {"rate_limit_per_min": 0}}).is_success
    assert all(client.get("/v1/models").is_success for _ in range(3))
    assert client.get(_STATUS).json()["stats"]["rate_limited_total"] == 2


def test_pre_send_retries_with_backoff_but_never_retries_a_dispatched_turn(
    runtime: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = runtime.context.muse.create_session
    attempts, delays = [], []

    async def connect(title: str):
        attempts.append(title)
        if len(attempts) < 3:
            raise MuseGatewayError("Muse 创建对话失败（HTTP 503）。")
        return await create(title)

    async def sleep(delay: float):
        delays.append(delay)

    monkeypatch.setattr(engine, "sleep", sleep)
    monkeypatch.setattr(runtime.context.muse, "create_session", connect)
    client = runtime.client
    first = client.post(_CHAT, json=_body(conversation_id="resilient"))
    assert first.is_success and len(attempts) == 3 and len(runtime.sent) == 1
    assert len(delays) == 2 and 0.5 <= delays[0] <= 0.75 and 1 <= delays[1] <= 1.5
    for error in (
        MuseGatewayError("Muse 读取回复失败（HTTP 404）。"),
        ConnectionError("connection lost after send"),
    ):
        runtime.replies.append(error)
        failure = client.post(_CHAT, json=_body(conversation_id="resilient"))
        assert failure.status_code == 502
    assert len(runtime.sent) == 3 and len(attempts) == 3
    assert client.get(_STATUS).json()["stats"]["retried_total"] == 2
    assert client.put("/api/settings", json={"api": {"retry_max": 0}}).is_success

    async def unavailable(title: str):
        attempts.append(title)
        raise TimeoutError("timeout creating session")

    monkeypatch.setattr(runtime.context.muse, "create_session", unavailable)
    offline = client.post(_CHAT, json=_body(conversation_id="no-retry"))
    assert offline.status_code == 504 and len(attempts) == 4 and len(delays) == 2


@pytest.mark.parametrize(
    ("exc", "status", "code", "action"),
    [
        (MuseAuthError("private-cookie"), 401, "muse_auth_error", "manual"),
        (ProxyRequiredError("private-proxy"), 502, "muse_proxy_error", "manual"),
        (MuseGatewayError("Muse 发送消息失败（HTTP 403）。"), 502, "muse_proxy_error", "manual"),
        (MuseGatewayError("Muse 发送消息失败（HTTP 429）。"), 429, "muse_rate_limited", "retry"),
        (MuseGatewayError("Muse 发送消息失败（HTTP 503）。"), 503, "muse_unavailable", "retry"),
        (
            MuseGatewayError("Muse 发送消息失败（HTTP 422）。"),
            502,
            "muse_configuration_error",
            "manual",
        ),
        (MuseGatewayError("Muse 读取回复超时。"), 504, "muse_timeout", "retry"),
        (MuseGatewayError("session not found"), 502, "muse_session_not_found", "new_session"),
    ],
)
def test_gateway_error_classification(
    runtime: Harness,
    exc: Exception,
    status: int,
    code: str,
    action: str,
) -> None:
    runtime.replies.append(exc)
    response = runtime.client.post(_CHAT, json=_body(model="muse-main"))
    assert response.status_code == status
    assert (
        response.json()["error"]["code"] == code
        and response.json()["error"]["muse_action"] == action
    )
    if status == 401:
        assert "控制台" in response.json()["error"]["message"]
    if status == 429:
        assert response.headers["retry-after"] == "60"
    assert len(runtime.sent) == 1 and "private" not in response.text
