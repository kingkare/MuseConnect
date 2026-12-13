from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from muse_connect.compat import engine, routes
from muse_connect.compat.sessions import SESSION_INDEX_KEY
from muse_connect.config import Settings
from muse_connect.main import build_runtime
from muse_connect.models import Attachment, AttachmentKind, MuseReply, utc_now
from muse_connect.muse.base import MuseAuthError, MuseGatewayError
from muse_connect.proxy import ProxyRequiredError
from muse_connect.web.app import AppContext
from tests.test_router import isolated_settings

_ADMIN = "fixture-admin-muse"
_KEY = "fixture-api-one"
_ADMIN_HEADERS = {"Authorization": f"Bearer {_ADMIN}"}
_CHAT = "/v1/chat/completions"
_MESSAGES = "/v1/messages"
_RESPONSES = "/v1/responses"
_STATUS = "/api/compat/status"
_CLEANUP = "/api/compat/cleanup"
_SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}}
_FUNCTION = {"name": "weather", "description": "查天气", "parameters": _SCHEMA}
_TOOLS = [{"type": "function", "function": _FUNCTION}]
_ANTHROPIC_TOOLS = [{"name": "weather", "description": "查天气", "input_schema": _SCHEMA}]
_CALL = '<muse_tool name="weather">{"city":"东京"}</muse_tool>'
_ANSWER = "这里是 Muse 的回复。"


def _message(text: str, role: str = "user") -> dict[str, str]:
    return {"role": role, "content": text}


def _body(path: str = _CHAT, *, model: str = "muse", **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"model": model}
    if path == _RESPONSES:
        body["input"] = "首条请求"
    else:
        body["messages"] = [_message("首条请求")]
    if path.startswith(_MESSAGES):
        body["max_tokens"] = 512
    return body | fields


def _events(response: httpx.Response) -> list[tuple[str, Any]]:
    events = []
    for block in response.text.split("\n\n"):
        lines = block.splitlines()
        data = [line.removeprefix("data: ") for line in lines if line.startswith("data: ")]
        if data:
            event = next(
                (line.removeprefix("event: ") for line in lines if line.startswith("event: ")), ""
            )
            events.append((event, "[DONE]" if data[0] == "[DONE]" else json.loads(data[0])))
    return events


@dataclass
class Harness:
    client: TestClient
    context: AppContext
    sent: list[tuple[str, str | None, list[Attachment] | None]] = field(default_factory=list)
    replies: deque[str | MuseReply | Exception] = field(default_factory=deque)

    async def send(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: Any = None,
    ) -> MuseReply:
        self.sent.append((text, session_id, attachments))
        reply = self.replies.popleft() if self.replies else _ANSWER
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, MuseReply):
            return reply
        return MuseReply(text=reply, session_id=session_id, last_seq=2 + len(self.sent))

    def ledger(self) -> dict[str, Any]:
        raw = self.client.portal.call(self.context.store.get_kv, SESSION_INDEX_KEY)
        return json.loads(raw or "{}")

    def save_ledger(self, value: dict[str, Any]) -> None:
        self.client.portal.call(self.context.store.set_kv, SESSION_INDEX_KEY, json.dumps(value))

    def entry_key(self, response: httpx.Response) -> str:
        identifier = response.headers["x-muse-conversation"]
        for key, record in self.ledger().items():
            if (
                record["conversation_id"] == identifier
                and (record["session_id"] or "") == response.headers["x-muse-session-id"]
            ):
                return key
        return identifier

    def muse_ids(self) -> set[str | None]:
        return {
            session.session_id
            for session in self.client.portal.call(self.context.muse.list_sessions)
        }


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    settings = isolated_settings(
        tmp_path, ADMIN_TOKEN=_ADMIN, API_KEYS=f" {_KEY}, fixture-api-two\n fixture-api-three "
    )
    app = build_runtime(settings)
    with TestClient(app, headers=_ADMIN_HEADERS | {"User-Agent": "TestSDK/1.0"}) as client:
        harness = Harness(client, app.state.context)
        monkeypatch.setattr(harness.context.muse, "send_message", harness.send)
        yield harness


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": f"bEaReR {_ADMIN}"},
        {"x-api-key": _ADMIN},
        {"Authorization": f"Bearer {_KEY}"},
        {"x-api-key": "fixture-api-two"},
        {"Authorization": "Bearer fixture-api-three"},
        {"x-api-key": _KEY, "Authorization": "Bearer wrong"},
    ],
)
def test_public_auth_accepts_both_headers(runtime: Harness, headers: dict[str, str]) -> None:
    del runtime.client.headers["Authorization"]
    assert runtime.client.get("/v1/models", headers=headers).status_code == 200


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES, _MESSAGES + "/count_tokens"])
def test_auth_missing_or_wrong_has_protocol_error(runtime: Harness, path: str) -> None:
    response = runtime.client.post(
        path, json=_body(path), headers={"Authorization": "Bearer wrong"}, params={"token": _KEY}
    )
    assert response.status_code == 401
    payload = response.json()
    error = payload["error"]
    assert error["type"] == "authentication_error"
    assert error["muse_action"] == "manual"
    if path.startswith(_MESSAGES):
        assert payload["type"] == "error"
        assert set(error) == {"type", "message", "muse_action"}
    else:
        assert set(error) == {"type", "message", "code", "muse_action"}
    assert not runtime.sent


@pytest.mark.parametrize(
    ("host", "status"), [("127.0.0.1", 200), ("::1", 200), ("192.0.2.10", 403)]
)
def test_no_configured_keys_requires_loopback(tmp_path: Path, host: str, status: int) -> None:
    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="", API_KEYS=" \n, , "))
    with TestClient(app, client=(host, 50500)) as client:
        response = client.get("/v1/models", headers={"X-Forwarded-For": "127.0.0.1"})
    assert response.status_code == status
    if status == 403:
        assert "API_KEYS" in response.json()["error"]["message"]


def test_models_list_is_a_superset_and_missing_v1_is_json(runtime: Harness) -> None:
    client = runtime.client
    models = client.get("/v1/models").json()
    ids = ["muse", "muse-side", "muse-main", "muse-ephemeral"]
    assert models["object"] == "list" and models["has_more"] is False
    assert (models["first_id"], models["last_id"]) == (ids[0], ids[-1])
    assert [model["id"] for model in models["data"]] == ids
    for model in models["data"]:
        assert model["object"] == model["type"] == "model"
        assert model["lifecycle"] == "active"
        assert model["display_name"] and model["owned_by"] == "muse-connect"
        assert model["created"] == int(datetime.fromisoformat(model["created_at"]).timestamp())
        assert client.get(f"/v1/models/{model['id']}").json() == model
    assert client.get("/v1/models/other").status_code == 404
    for response in (client.get("/v1/unknown"), client.post("/v1/responses/compact")):
        assert response.status_code == 404
        assert "error" in response.json()
    assert client.get("/any/spa/page").headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES])
def test_nonstream_reply_and_headers(
    runtime: Harness, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    interject = AsyncMock()
    monkeypatch.setattr(runtime.context.muse, "interject", interject)
    response = runtime.client.post(path, json=_body(path, model="client-model-variant"))
    assert response.status_code == 200, response.text
    interject.assert_not_awaited()
    body = response.json()
    assert body["model"] == "client-model-variant"
    if path == _CHAT:
        assert body["id"].startswith("chatcmpl-") and body["object"] == "chat.completion"
        assert body["choices"] == [
            {"index": 0, "message": _message(_ANSWER, "assistant"), "finish_reason": "stop"}
        ]
        assert body["usage"]["prompt_tokens"] >= 1
        assert body["usage"]["completion_tokens"] >= 1
    elif path == _MESSAGES:
        assert body["id"].startswith("msg_") and body["type"] == "message"
        assert body["stop_reason"] == "end_turn"
        assert body["content"] == [{"type": "text", "text": _ANSWER}]
        count = runtime.client.post(path + "/count_tokens", json=_body(path, model=body["model"]))
        assert count.json() == {"input_tokens": body["usage"]["input_tokens"]}
        assert len(runtime.sent) == 1
    else:
        assert body["id"].startswith("resp_") and body["object"] == "response"
        assert body["status"] == "completed"
        assert body["output"][0]["content"][0]["text"] == _ANSWER
        assert body["usage"]["input_tokens_details"] == {
            "cached_tokens": 0,
            "cache_write_tokens": 0,
        }
        assert body["usage"]["output_tokens_details"] == {"reasoning_tokens": 0}
    assert response.headers["x-muse-mode"] == "side"
    assert response.headers["x-muse-session-id"] in runtime.muse_ids() - {None, "mock-research"}
    assert re.fullmatch(r"conv_[0-9a-f]{32}", response.headers["x-muse-conversation"])
    assert body["conversation_id"] == response.headers["x-muse-conversation"]


@pytest.mark.parametrize(
    ("path", "tools"),
    [
        (_CHAT, _TOOLS),
        (_MESSAGES, _ANTHROPIC_TOOLS),
        (_RESPONSES, [{"type": "function", **_FUNCTION}]),
    ],
)
def test_stream_deltas_and_native_tool_events(
    runtime: Harness, path: str, tools: list[dict]
) -> None:
    text = "今天晴。" * 81
    runtime.replies.append(text + _CALL)
    response = runtime.client.post(
        path, json=_body(path, stream=True, tools=tools, stream_options={"include_usage": True})
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-muse-session-id"] == runtime.sent[0][1]
    events = _events(response)
    if path == _CHAT:
        chunks = [data for _, data in events[:-1]]
        assert events[-1] == ("", "[DONE]")
        assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
        assert all(chunk["id"] == chunks[0]["id"] for chunk in chunks)
        assert all(chunk["usage"] is None for chunk in chunks[:-1])
        assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["total_tokens"] > 0
        assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
        call = chunks[-4]["choices"][0]["delta"]["tool_calls"][0]
        assert call["index"] == 0 and call["id"].startswith("call_")
        assert call["function"] == {"name": "weather", "arguments": ""}
        arguments = chunks[-3]["choices"][0]["delta"]["tool_calls"][0]
        assert arguments["index"] == 0 and json.loads(arguments["function"]["arguments"]) == {"city": "东京"}
        deltas = [chunk["choices"][0]["delta"]["content"] for chunk in chunks[1:-4]]
    elif path == _MESSAGES:
        assert [name for name, _ in events] == [
            "message_start",
            "content_block_start",
            *["content_block_delta"] * 3,
            "content_block_stop",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
        assert all(name == data["type"] for name, data in events)
        assert events[0][1]["message"]["content"] == []
        assert events[-2][1]["delta"]["stop_reason"] == "tool_use"
        block = events[-5][1]["content_block"]
        assert block["input"] == {} and block["id"].startswith("toolu_")
        assert json.loads(events[-4][1]["delta"]["partial_json"]) == {"city": "东京"}
        deltas = [data["delta"]["text"] for _, data in events[2:5]]
    else:
        assert [name for name, _ in events] == [
            "response.created",
            "response.output_item.added",
            "response.content_part.added",
            *["response.output_text.delta"] * 3,
            "response.output_text.done",
            "response.output_item.done",
            "response.output_item.added",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
            "response.output_item.done",
            "response.completed",
        ]
        assert [data["sequence_number"] for _, data in events] == list(range(len(events)))
        assert events[0][1]["response"]["output"] == []
        assert events[0][1]["response"]["id"] == events[-1][1]["response"]["id"]
        output = events[-1][1]["response"]["output"]
        assert output[0]["content"][0]["text"] == text
        assert output[1]["type"] == "function_call" and output[1]["call_id"].startswith("call_")
        assert output[1]["arguments"] == events[-4][1]["delta"] == events[-3][1]["arguments"]
        deltas = [data["delta"] for _, data in events[3:6]]
    assert len(deltas) == 3 and max(map(len, deltas)) <= 160
    assert "".join(deltas) == text


@pytest.mark.parametrize(
    ("model", "overrides", "default_mode", "expected"),
    [
        ("muse", {}, "side", "side"),
        ("muse", {}, "main", "main"),
        ("muse-side", {}, "main", "side"),
        ("muse-main", {}, "side", "main"),
        ("muse-ephemeral", {}, "main", "ephemeral"),
        ("claude-haiku-test", {}, "main", "ephemeral"),
        ("other-name", {}, "main", "main"),
        ("muse-main", {"X-Muse-Mode": "side"}, "main", "side"),
    ],
)
def test_mode_resolution(
    runtime: Harness, model: str, overrides: dict[str, str], default_mode: str, expected: str
) -> None:
    assert (
        runtime.client.put(
            "/api/settings", json={"api": {"default_mode": default_mode}}
        ).status_code
        == 200
    )
    response = runtime.client.post(_CHAT, headers=overrides, json=_body(model=model))
    assert response.status_code == 200
    sid = runtime.sent[-1][1]
    assert response.headers["x-muse-mode"] == expected and response.json()["model"] == model
    if expected == "main":
        assert sid is None and response.headers["x-muse-session-id"] == ""
        assert runtime.client.portal.call(runtime.context.store.is_event_handled, "main:seq:3")
    elif expected == "ephemeral":
        assert sid is not None and sid not in runtime.muse_ids()
        assert runtime.client.get(_STATUS).json()["sessions"] == []
    else:
        assert sid is not None and sid in runtime.muse_ids()


def test_side_turns_reuse_only_matching_prefix_then_replay_edited_history(runtime: Harness) -> None:
    system = _message("系统约定", "developer")
    first = _message("原问题")
    next_user = _message("追问")
    assistant = _message(_ANSWER, "assistant")
    one = runtime.client.post(_CHAT, json=_body(messages=[system, first]))
    two = runtime.client.post(_CHAT, json=_body(messages=[system, first, assistant, next_user]))
    assert one.status_code == two.status_code == 200
    logical_id = one.headers["x-muse-conversation"]
    key = runtime.entry_key(one)
    assert two.headers["x-muse-conversation"] == logical_id
    sid = one.headers["x-muse-session-id"]
    assert two.headers["x-muse-session-id"] == sid
    assert runtime.sent[0][0] == "developer:\n系统约定\n\nuser:\n原问题"
    assert runtime.sent[1][0] == "user:\n追问"
    assert runtime.ledger()[key]["synced"] == 4
    edited = [_message("改写的追问"), assistant, _message("新问题")]
    three = runtime.client.post(_CHAT, json=_body(messages=[system, first, assistant, *edited]))
    assert three.status_code == 200 and three.headers["x-muse-conversation"] == logical_id
    assert three.headers["x-muse-session-id"] != sid and sid not in runtime.muse_ids()
    assert runtime.sent[2][0].startswith("developer:\n系统约定\n\nuser:\n原问题")
    assert "assistant:\n" in runtime.sent[2][0] and runtime.sent[2][0].endswith("user:\n新问题")
    assert runtime.ledger()[key]["turns"] == 3


def test_side_extension_with_different_assistant_keeps_that_message(runtime: Harness) -> None:
    first = _message("起点")
    one = runtime.client.post(_CHAT, json=_body(messages=[first]))
    two = runtime.client.post(
        _CHAT, json=_body(messages=[first, _message("补写的回复", "assistant"), _message("追问")])
    )
    assert two.headers["x-muse-session-id"] == one.headers["x-muse-session-id"]
    assert runtime.sent[-1][0] == "assistant:\n补写的回复\n\nuser:\n追问"


def test_legacy_header_ignores_system_in_key_but_rebuilds_when_logical_ids_disabled(
    runtime: Harness,
) -> None:
    assert runtime.client.put("/api/settings", json={"api": {"conversations_enabled": False}}).is_success
    headers = {"X-Muse-Conversation": "job-42"}
    initial = [_message("开始"), _message("前文", "assistant")]
    one = runtime.client.post(
        _MESSAGES, headers=headers, json=_body(_MESSAGES, messages=initial, system="第一版")
    )
    body = _body(
        _MESSAGES,
        messages=[*initial, _message("继续")],
        system=[{"type": "text", "text": "第二版"}],
    )
    two = runtime.client.post(_MESSAGES, headers=headers, json=body)
    assert one.headers["x-muse-conversation"] == two.headers["x-muse-conversation"]
    assert one.headers["x-muse-session-id"] != two.headers["x-muse-session-id"]
    assert runtime.sent[-1][0].startswith("system:\n第二版")
    three = runtime.client.post(
        _MESSAGES, headers=headers | {"Authorization": f"Bearer {_KEY}"}, json=body
    )
    assert three.headers["x-muse-conversation"] != one.headers["x-muse-conversation"]
    assert three.headers["x-muse-session-id"] != two.headers["x-muse-session-id"]


@pytest.mark.parametrize(
    ("path", "hint"),
    [
        (_CHAT, {"user": "client-conversation"}),
        (_MESSAGES, {"metadata": {"user_id": "client-conversation"}}),
    ],
)
def test_client_hint_preserves_key_on_a_rewind(runtime: Harness, path: str, hint: dict) -> None:
    one = runtime.client.post(path, json=_body(path, **hint))
    two = runtime.client.post(path, json=_body(path, messages=[_message("不同的首条请求")], **hint))
    assert one.headers["x-muse-conversation"] == two.headers["x-muse-conversation"]
    assert one.headers["x-muse-session-id"] != two.headers["x-muse-session-id"]


def test_pins_existing_side_only_and_cleanup_preserves_it(runtime: Harness) -> None:
    client = runtime.client
    response = client.post(
        _CHAT,
        headers={"X-Muse-Session": "mock-research", "X-Muse-Mode": "main"},
        json=_body(model="muse-ephemeral"),
    )
    assert response.headers["x-muse-mode"] == "side"
    assert response.headers["x-muse-session-id"] == "mock-research"
    assert runtime.sent[0][1] == "mock-research"
    assert (
        client.post(_CHAT, headers={"X-Muse-Session": "missing"}, json=_body()).status_code == 400
    )
    assert client.post(_CLEANUP, json={"all": True}).json() == {"ok": True, "removed": 1, "files_removed": 0}
    assert runtime.muse_ids() == {None, "mock-research"}


def test_pinning_an_api_owned_chat_preserves_it_even_after_both_mappings_are_removed(
    runtime: Harness,
) -> None:
    one = runtime.client.post(_CHAT, json=_body())
    sid = one.headers["x-muse-session-id"]
    two = runtime.client.post(
        _CHAT, json=_body(), headers={"X-Muse-Session": sid, "X-Muse-Conversation": "pin"}
    )
    assert two.headers["x-muse-session-id"] == sid
    assert runtime.client.post(_CLEANUP, json={"all": True}).json()["removed"] == 2
    assert sid in runtime.muse_ids()


@pytest.mark.parametrize(
    ("failure", "expected", "kind"),
    [
        (MuseAuthError("private cookie"), 401, "authentication_error"),
        (MuseGatewayError("private gateway detail"), 502, "api_error"),
        (ProxyRequiredError("private proxy detail"), 502, "api_error"),
        (MuseReply(text="", timed_out=True), 504, "api_error"),
    ],
)
def test_ephemeral_deleted_on_gateway_failure(
    runtime: Harness, failure: Exception, expected: int, kind: str
) -> None:
    runtime.replies.append(failure)
    baseline = runtime.muse_ids()
    response = runtime.client.post(_CHAT, json=_body(model="muse-ephemeral"))
    assert response.status_code == expected
    assert response.json()["error"]["type"] == kind and "private" not in response.text
    if expected == 401:
        assert "Cookie" in response.json()["error"]["message"]
    assert runtime.muse_ids() == baseline and not runtime.ledger()


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES])
def test_stream_mid_turn_error_uses_native_error_frame(runtime: Harness, path: str) -> None:
    runtime.replies.append(MuseGatewayError("秘密上游请求"))
    response = runtime.client.post(path, json=_body(path, stream=True))
    assert response.status_code == 200 and "秘密上游请求" not in response.text
    first, error = _events(response)
    assert first[0] == {_CHAT: "", _MESSAGES: "message_start", _RESPONSES: "response.created"}[path]
    assert error[0] == "error"
    if path == _RESPONSES:
        assert error[1]["type"] == "error" and error[1]["code"] == "muse_gateway_error"
    else:
        assert error[1]["error"]["type"] == "api_error"


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES])
def test_tool_call_round_trip_sends_tool_result_without_repeating_history(
    runtime: Harness, path: str
) -> None:
    text = "查一下。"
    runtime.replies.append(text + _CALL)
    first = _message("东京天气？")
    if path == _CHAT:
        fields = {
            "tools": _TOOLS,
            "tool_choice": {"type": "function", "function": {"name": "weather"}},
        }
        body = _body(path, messages=[first], **fields)
    elif path == _MESSAGES:
        fields = {"tools": _ANTHROPIC_TOOLS, "tool_choice": {"type": "any"}}
        body = _body(path, messages=[first], **fields)
    else:
        fields = {"tools": [{"type": "function", **_FUNCTION}, {"type": "web_search"}]}
        body = _body(path, input="东京天气？", instructions="简短回答", **fields)
    one = runtime.client.post(path, json=body)
    assert one.status_code == 200, one.text
    result = one.json()
    if path == _CHAT:
        choice = result["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assistant = choice["message"]
        call = assistant["tool_calls"][0]["id"]
        body["messages"] += [assistant, {"role": "tool", "tool_call_id": call, "content": "晴"}]
        assert "必须调用 weather" in runtime.sent[0][0]
    elif path == _MESSAGES:
        assert result["stop_reason"] == "tool_use"
        call = result["content"][1]["id"]
        body["messages"] += [
            {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "略"}, *result["content"]],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call,
                        "is_error": True,
                        "content": [{"type": "text", "text": "暂不可用"}],
                    }
                ],
            },
        ]
        assert "必须调用至少一个工具" in runtime.sent[0][0]
    else:
        call = result["output"][1]["call_id"]
        assert result["output"][1]["type"] == "function_call"
        body["input"] = [
            first,
            *result["output"],
            {"type": "function_call_output", "call_id": call, "output": "晴"},
        ]
        body["previous_response_id"] = "resp_ignored"
        assert "web_search" not in runtime.sent[0][0]
    assert "JSON Schema:" in runtime.sent[0][0] and "等待客户端返回实际结果" in runtime.sent[0][0]

    two = runtime.client.post(path, json=body)
    assert two.status_code == 200, two.text
    assert one.headers["x-muse-session-id"] == two.headers["x-muse-session-id"]
    sent = runtime.sent[-1][0]
    assert sent == (
        f"[ERROR] weather ({call})\n暂不可用" if path == _MESSAGES else f"[OK] weather ({call})\n晴"
    )


def test_unknown_invalid_or_disallowed_tools_remain_text_and_policy_refreshes(
    runtime: Harness,
) -> None:
    assert runtime.client.put("/api/settings", json={"api": {"tool_validation": False}}).is_success
    unknown = '<muse_tool name="unknown">{"a":1}</muse_tool>'
    invalid = '<muse_tool name="weather">[invalid]</muse_tool>'
    visible = f"前{unknown}中{invalid}后"
    runtime.replies.extend((visible, _CALL))
    one = runtime.client.post(_CHAT, json=_body(tools=_TOOLS))
    message = one.json()["choices"][0]["message"]
    assert message == _message(visible, "assistant")
    update = runtime.client.put("/api/settings", json={"api": {"tools_enabled": False}})
    assert update.json()["reloaded_sections"] == ["api"]
    two = runtime.client.post(
        _CHAT, json=_body(tools=_TOOLS, messages=[_message("首条请求"), message, _message("继续")])
    )
    assert two.headers["x-muse-tools"] == "disabled"
    assert one.headers["x-muse-session-id"] == two.headers["x-muse-session-id"]
    assert "本轮没有可用" in runtime.sent[-1][0]
    assert "JSON Schema:" not in runtime.sent[-1][0] and "首条请求" not in runtime.sent[-1][0]
    assert two.json()["choices"][0]["message"] == _message(_CALL, "assistant")


def test_changed_tool_schema_is_sent_incrementally(runtime: Harness) -> None:
    one = runtime.client.post(_CHAT, json=_body(tools=_TOOLS))
    two = runtime.client.post(
        _CHAT,
        json=_body(
            tools=[{"type": "function", "function": _FUNCTION | {"description": "新描述"}}],
            messages=[_message("首条请求"), _message(_ANSWER, "assistant"), _message("继续")],
        ),
    )
    assert one.headers["x-muse-session-id"] == two.headers["x-muse-session-id"]
    assert "新描述" in runtime.sent[-1][0] and "首条请求" not in runtime.sent[-1][0]


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES])
def test_images_are_inline_only(
    runtime: Harness, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = "http://127.0.0.1:19/sensitive?key=do-not-fetch"
    data = "iVBORw0KGgo="
    if path == _CHAT:
        parts = [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
            {"type": "image_url", "image_url": {"url": remote}},
        ]
    else:
        parts = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": data},
            },
            {"type": "image", "source": {"type": "url", "url": remote}},
        ]

    async def unexpected_request(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Remote image must not be fetched")

    monkeypatch.setattr(httpx.AsyncClient, "request", unexpected_request)
    response = runtime.client.post(
        path, json=_body(path, messages=[{"role": "user", "content": parts}])
    )
    assert response.status_code == 200
    sent, _, attachments = runtime.sent[0]
    assert remote not in sent and data not in sent and "略过远程图片" in sent
    assert len(attachments) == 1
    image = attachments[0]
    assert (image.kind, image.data_b64, image.mime_type, image.filename) == (
        AttachmentKind.IMAGE,
        data,
        "image/png",
        "image-1.png",
    )
    assert image.url is None and image.local_path is None


def test_prompt_budget_preserves_newest_and_tool_output_has_its_own_cap(runtime: Harness) -> None:
    client = runtime.client
    assert client.put("/api/settings", json={"api": {"max_prompt_chars": 4000}}).status_code == 200
    latest = "这段完整保留" * 500
    response = client.post(
        _CHAT,
        json=_body(
            messages=[_message("过往" * 5000), _message(_ANSWER, "assistant"), _message(latest)]
        ),
    )
    assert response.status_code == 200
    sent = runtime.sent[0][0]
    assert len(sent) <= 4000 and "[部分上下文已截断]" in sent
    assert sent.endswith("user:\n" + latest)
    assert client.post(_CHAT, json=_body(messages=[_message("字" * 4100)])).status_code == 400
    assert len(runtime.sent) == 1
    assert client.put("/api/settings", json={"api": {"max_prompt_chars": 40000}}).status_code == 200
    found = client.post(
        _CHAT,
        json=_body(messages=[{"role": "tool", "tool_call_id": "call_x", "content": "a" * 20000}]),
    )
    assert found.status_code == 200
    result = runtime.sent[-1][0]
    assert result.startswith("[OK] tool (call_x)\n")
    assert result.endswith("[工具输出已截断]") and len(result.split("\n", 1)[1]) == 12000


def test_admin_status_delete_and_no_secrets_or_transcripts_in_metadata(runtime: Harness) -> None:
    client = runtime.client
    prompt = "只该出现于上游聊天的文本91283"
    one = client.post(
        _CHAT, json=_body(messages=[_message(prompt)]), headers={"X-Muse-Conversation": "custom-42"}
    )
    logical_id = one.headers["x-muse-conversation"]
    key, sid = runtime.entry_key(one), one.headers["x-muse-session-id"]
    bad = client.post(_CHAT, json=_body(), headers={"Authorization": "Bearer invalid"})
    assert bad.status_code == 401
    status = client.get(_STATUS).json()
    assert status.keys() == {
        "enabled",
        "default_mode",
        "tools_enabled",
        "keys_configured",
        "admin_token_configured",
        "models",
        "endpoints",
        "sessions",
        "stats",
        "files",
    }
    assert status["keys_configured"] and status["admin_token_configured"]
    assert status["stats"] == {
        "requests_total": 2, "active_requests": 0, "errors_total": 1,
        "rate_limited_total": 0, "retried_total": 0,
    }
    assert status["files"] == {"count": 0, "bytes": 0}
    assert {model["mode"] for model in status["models"]} == {"default", "side", "main", "ephemeral"}
    (session,) = status["sessions"]
    assert session.keys() == {
        "conversation_key",
        "session_id",
        "mode",
        "title",
        "client",
        "model",
        "protocol",
        "turns",
        "created_at",
        "last_used_at",
        "conversation_id",
    }
    assert (session["conversation_key"], session["session_id"], session["turns"]) == (key, sid, 1)
    assert session["conversation_id"] == logical_id == "custom-42"
    assert session["client"] == "TestSDK" and session["title"] == f"[API] TestSDK {key[:6]}"
    assert session["created_at"].endswith("Z") and session["last_used_at"].endswith("Z")
    activities = [
        event
        for event in client.get("/api/activities").json()["activities"]
        if event["kind"] == "api"
    ]
    assert len(activities) == 2 and activities[0]["title"] == "API · openai · side"
    metadata = activities[0]["metadata"]
    assert len(metadata["conversation_key"]) < len(key) and key.startswith(
        metadata["conversation_key"]
    )
    assert {"model", "mode", "duration_ms", "input_tokens", "output_tokens"} <= metadata.keys()
    contents = repr((status, runtime.ledger(), activities, bad.json()))
    assert all(
        value not in contents
        for value in (prompt, _ADMIN, _KEY, _ANSWER, "Bearer invalid")
    )
    assert logical_id not in repr(activities)
    assert client.get(_STATUS, headers={"Authorization": f"Bearer {_KEY}"}).status_code == 401
    path = f"/api/compat/sessions/{key}"
    assert client.delete(path).json() == {"ok": True, "removed": True, "conversation_key": key}
    assert client.delete(path).json() == {"ok": True, "removed": False, "conversation_key": key}
    assert client.delete("/api/compat/sessions/missing").json() == {
        "ok": True,
        "removed": False,
        "conversation_key": "missing",
    }
    assert sid not in runtime.muse_ids() and not runtime.ledger()


def test_cleanup_uses_idle_cutoff_and_recovers_hidden_ephemeral_orphan(runtime: Harness) -> None:
    client = runtime.client
    one = client.post(_CHAT, json=_body())
    two = client.post(_CHAT, json=_body(model="muse-main"))
    one_key = runtime.entry_key(one)
    rows = runtime.ledger()
    session = client.portal.call(runtime.context.muse.create_session, "orphan")
    rows["ephemeral:orphan"] = rows[one_key] | {
        "session_id": session.session_id,
        "mode": "ephemeral",
        "last_used_at": (utc_now() - timedelta(minutes=11)).isoformat(),
    }
    rows[one_key]["last_used_at"] = (utc_now() - timedelta(hours=73)).isoformat()
    runtime.save_ledger(rows)
    assert session.session_id not in {
        item["session_id"] for item in client.get(_STATUS).json()["sessions"]
    }
    assert client.post(_CLEANUP, json={"all": False}).json() == {"ok": True, "removed": 2, "files_removed": 0}
    assert {item["conversation_key"] for item in client.get(_STATUS).json()["sessions"]} == {
        runtime.entry_key(two),
    }
    assert client.post(_CLEANUP, json={"all": True}).json() == {"ok": True, "removed": 1, "files_removed": 0}
    assert runtime.muse_ids() == {None, "mock-research"}


def test_failed_delete_keeps_ownership_for_retry(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = runtime.client.post(_CHAT, json=_body())
    key = runtime.entry_key(response)

    async def failed_delete(_sid: str) -> bool:
        raise MuseGatewayError("private upstream detail")

    with monkeypatch.context() as patch:
        patch.setattr(runtime.context.muse, "delete_session", failed_delete, raising=False)
        failed = runtime.client.delete(f"/api/compat/sessions/{key}")
        assert failed.status_code == 502 and "private" not in failed.text
        assert runtime.ledger()[key]["owned"] is True
    assert runtime.client.delete(f"/api/compat/sessions/{key}").json()["removed"] is True


def test_auto_cleanup_is_throttled_and_only_removes_owned_idle_chats(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = 1.0
    monkeypatch.setattr(engine, "monotonic", lambda: clock)
    client = runtime.client
    one = client.post(_CHAT, json=_body())
    two = client.post(_CHAT, json=_body(model="muse-main"))
    three = client.post(
        _CHAT, headers={"X-Muse-Session": "mock-research"}, json=_body(model="muse-side")
    )
    rows = runtime.ledger()
    for row in rows.values():
        row["last_used_at"] = (utc_now() - timedelta(hours=73)).isoformat()
    runtime.save_ledger(rows)
    clock += 599
    client.get("/v1/models")
    assert one.headers["x-muse-session-id"] in runtime.muse_ids()
    clock += 2
    client.get("/v1/models")

    async def wait_for_cleanup() -> None:
        async with asyncio.timeout(3):
            while len(json.loads(await runtime.context.store.get_kv(SESSION_INDEX_KEY))) == 3:
                await asyncio.sleep(0.01)

    client.portal.call(wait_for_cleanup)
    assert one.headers["x-muse-session-id"] not in runtime.muse_ids()
    assert set(runtime.ledger()) == {
        runtime.entry_key(two),
        runtime.entry_key(three),
    }


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES])
def test_stream_starts_before_reply_and_shields_turn_on_disconnect(
    runtime: Harness,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    monkeypatch.setattr(routes, "_KEEP_ALIVE_SECONDS", 0.01)

    async def exercise_disconnect() -> None:
        resume = asyncio.Event()
        disconnect = asyncio.Event()
        upstream_started = asyncio.Event()
        frames: list[bytes] = []
        queue = runtime.context.store.subscribe_activities()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "POST",
            "path": path,
            "root_path": "",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {_ADMIN}".encode())],
            "scheme": "http",
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
        body = json.dumps(_body(path, model="muse-ephemeral", stream=True)).encode()

        async def receive() -> dict:
            nonlocal body
            if body:
                data, body = body, b""
                return {"type": "http.request", "body": data, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                frames.append(message["body"])
                if b"keep-alive" in frames[-1] or b"event: ping" in frames[-1]:
                    disconnect.set()

        async def delayed(_text: str, *, session_id: str, **_kwargs: Any) -> MuseReply:
            upstream_started.set()
            await resume.wait()
            return MuseReply(text=_ANSWER, session_id=session_id)

        monkeypatch.setattr(runtime.context.muse, "send_message", delayed)
        try:
            async with asyncio.timeout(3):
                await runtime.client.app(scope, receive, send)
                assert upstream_started.is_set() and disconnect.is_set()
                assert len(frames) == 2
                opening = {
                    _CHAT: b'"role":"assistant"',
                    _MESSAGES: b"event: message_start",
                    _RESPONSES: b"event: response.created",
                }
                assert opening[path] in frames[0]
                records = json.loads(await runtime.context.store.get_kv(SESSION_INDEX_KEY))
                assert len(records) == 1
                assert next(iter(records.values()))["mode"] == "ephemeral"
                resume.set()
                while (await queue.get()).kind != "api":
                    pass
                assert await runtime.context.store.get_kv(SESSION_INDEX_KEY) == "{}"
                assert {
                    session.session_id for session in await runtime.context.muse.list_sessions()
                } == {None, "mock-research"}
        finally:
            resume.set()
            runtime.context.store.unsubscribe_activities(queue)

    runtime.client.portal.call(exercise_disconnect)


def test_json_errors_and_byte_limit_use_native_shape(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = runtime.client
    assert routes._MAX_BODY_BYTES == 20 * 1024 * 1024
    monkeypatch.setattr(routes, "_MAX_BODY_BYTES", 128)
    assert client.post(_CHAT, content=b"{" * 129).status_code == 413
    chunked = client.post(_MESSAGES, content=iter((b"{" * 65, b"{" * 65)))
    assert chunked.status_code == 413 and chunked.json()["error"]["type"] == "request_too_large"
    bad = client.post(_CHAT, content=b'{"model":NaN}')
    assert bad.status_code == 400 and bad.json()["error"]["type"] == "invalid_request_error"
    assert not runtime.sent


def test_api_settings_hot_reload_disable_rekey_reset_and_validate(runtime: Harness) -> None:
    client = runtime.client
    before = client.get("/api/settings").json()["api"]
    assert before == {
        "enabled": True,
        "keys": "••••••••",
        "has_keys": True,
        "default_mode": "side",
        "tools_enabled": True,
        "max_prompt_chars": 200000,
        "side_idle_hours": 72,
        "files_enabled": True,
        "file_max_bytes": 2097152,
        "file_total_bytes": 20971520,
        "file_ttl_hours": 24,
        "conversations_enabled": True,
        "lock_timeout_sec": 120,
        "tool_validation": True,
        "tool_repair_retries": 1,
        "tool_repeat_limit": 3,
        "tool_nudge": True,
        "rate_limit_per_min": 0,
        "max_concurrency": 8,
        "retry_max": 2,
    }
    off = client.put("/api/settings", json={"api": {"enabled": False, "keys": ""}})
    assert off.json()["settings"]["api"] == before | {
        "enabled": False,
        "keys": "",
        "has_keys": False,
    }
    assert client.get(_STATUS).json()["enabled"] is False
    disabled = client.post(_MESSAGES, json=_body(_MESSAGES))
    assert (
        disabled.status_code == 404 and "API 兼容接口未启用" in disabled.json()["error"]["message"]
    )
    assert (
        client.put(
            "/api/settings", json={"api": {"enabled": True, "keys": "rotated-api-key"}}
        ).status_code
        == 200
    )
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {_KEY}"}).status_code == 401
    assert (
        client.get("/v1/models", headers={"Authorization": "Bearer rotated-api-key"}).status_code
        == 200
    )
    for patch in (
        {"max_prompt_chars": 3999},
        {"max_prompt_chars": 2000001},
        {"max_prompt_chars": 4000.5},
        {"side_idle_hours": -1},
        {"side_idle_hours": 8761},
        {"side_idle_hours": True},
        {"default_mode": "invalid"},
        {"tools_enabled": "true"},
        {"keys": 99},
    ):
        assert client.put("/api/settings", json={"api": patch}).status_code == 400
    restored = client.post("/api/settings/reset", json={"section": "api"})
    assert restored.json()["settings"]["api"] == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("API_DEFAULT_MODE", "other"),
        ("API_SIDE_IDLE_HOURS", 8761),
        ("API_MAX_PROMPT_CHARS", 3999),
    ],
)
def test_env_api_limits_are_validated(name: str, value: str | int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{name: value})


@pytest.mark.parametrize(
    ("key", "low", "high"),
    [
        ("file_max_bytes", 1024, 33554432),
        ("file_total_bytes", 1024, 536870912),
        ("file_ttl_hours", 1, 720),
        ("lock_timeout_sec", 1, 900),
        ("tool_repair_retries", 0, 3),
        ("rate_limit_per_min", 0, 6000),
        ("max_concurrency", 1, 64),
        ("retry_max", 0, 5),
    ],
)
def test_v2_setting_ranges_match_env_and_runtime(
    runtime: Harness, key: str, low: int, high: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = f"API_{key.upper()}"
    for value in (low, high, low - 1, high + 1):
        monkeypatch.setenv(name, str(value))
        client = runtime.client
        patch = client.put("/api/settings", json={"api": {key: value}})
        if low <= value <= high:
            assert getattr(Settings(_env_file=None), f"api_{key}") == value
            assert patch.json()["settings"]["api"][key] == value
        else:
            with pytest.raises(ValidationError):
                Settings(_env_file=None)
            assert patch.status_code == 400
