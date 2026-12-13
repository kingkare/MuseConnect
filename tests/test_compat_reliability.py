"""Coverage for the two issue #6 reliability fixes: zero-call nudging and repeat circuit breaking."""

from __future__ import annotations

import json
from typing import Any

import pytest

from muse_connect.compat.prompt import TOOL_NUDGE, _call_streaks, looks_like_plan
from muse_connect.compat.schema import CompatCall, CompatMessage, CompatToolResult
from tests.test_compat_api import (
    _ANSWER,
    _ANTHROPIC_TOOLS,
    _CALL,
    _CHAT,
    _FUNCTION,
    _MESSAGES,
    _RESPONSES,
    _TOOLS,
    Harness,
    _body,
    _message,
)
from tests.test_compat_api import runtime as runtime

_TOOLS_BY_PATH = {
    _CHAT: _TOOLS,
    _MESSAGES: _ANTHROPIC_TOOLS,
    _RESPONSES: [{"type": "function", **_FUNCTION}],
}


def _tools(path: str) -> list[dict[str, Any]]:
    return json.loads(json.dumps(_TOOLS_BY_PATH[path]))

_PLANS = (
    "Checking for note.txt and updating its version line.",
    "I'll check memory and the workspace for patch.txt before applying the edit.",
    "Creating `calc.js` and running it with Node.",
    "我先找到 patch.txt 看它要改什么，再动手喵。",
    "好的喵，我来写好并运行验证。",
)
_ANSWERS = (
    _ANSWER,
    "可以。这个仓库使用 MIT 许可证。",
    "I checked the workspace; note.txt is not there.",
    "```python\nprint(1)\n```",
    "x" * 1300 + " Let me know if you need more.",
)


@pytest.mark.parametrize("text", _PLANS)
def test_plan_shaped_replies_are_detected(text: str) -> None:
    assert looks_like_plan(text)


@pytest.mark.parametrize("text", _ANSWERS)
def test_answers_and_deliverables_are_not_plans(text: str) -> None:
    assert not looks_like_plan(text)


def test_call_streaks_count_identical_calls_without_is_error() -> None:
    messages = (
        CompatMessage("assistant", (CompatCall("a1", "run", '{"cmd":"node t.js"}'),)),
        CompatMessage("tool", (CompatToolResult("a1", "exit 127", "run"),)),
        CompatMessage("assistant", (CompatCall("a2", "run", '{"cmd":"node t.js"}'),)),
        CompatMessage("tool", (CompatToolResult("a2", "exit 127", "run"),)),
        CompatMessage("assistant", (CompatCall("a3", "read", '{"path":"t.js"}'),)),
        CompatMessage("tool", (CompatToolResult("a3", "ok", "read"),)),
        CompatMessage("assistant", (CompatCall("a4", "run", '{"cmd":"node t.js"}'),)),
        CompatMessage("tool", (CompatToolResult("a4", "exit 127", "run"),)),
    )
    assert _call_streaks(messages) == {"a1": 1, "a2": 2, "a3": 1, "a4": 1}


def _history(calls: list[dict[str, str]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [_message("把这三项检查跑通")]
    for call in calls:
        messages.append(
            {"role": "assistant", "content": None, "tool_calls": [call | {"type": "function"}]}
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": "bash: node: command not found",
            }
        )
    return messages


def _tool_call(identifier: str, command: str = "node calc.js") -> dict[str, str]:
    return {
        "id": identifier,
        "function": {"name": "run_command", "arguments": json.dumps({"command": command})},
    }


_RUNNER = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "执行命令",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
]


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES])
def test_plan_only_reply_is_nudged_before_the_client_sees_it(runtime: Harness, path: str) -> None:
    runtime.replies.extend((_PLANS[0], _CALL))
    body = _body(path, tools=_tools(path), tool_choice="auto")
    body["messages" if path != _RESPONSES else "input"] = [_message("把 note.txt 的版本行改成 1.4")]
    one = runtime.client.post(path, json=body)
    assert one.is_success, one.text
    assert len(runtime.sent) == 2
    assert runtime.sent[1][0] == TOOL_NUDGE
    assert _PLANS[0] not in one.text and "weather" in one.text


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES])
def test_answer_without_tool_need_is_returned_without_extra_round_trip(
    runtime: Harness, path: str
) -> None:
    runtime.replies.append(_ANSWER)
    body = _body(path, tools=_tools(path), tool_choice="auto")
    one = runtime.client.post(path, json=body)
    assert one.is_success, one.text
    assert len(runtime.sent) == 1
    assert _ANSWER in one.text


@pytest.mark.parametrize("path", [_CHAT, _MESSAGES, _RESPONSES])
def test_required_tool_choice_fails_loudly_instead_of_ending_silently(
    runtime: Harness, path: str
) -> None:
    runtime.replies.extend((_PLANS[1], _ANSWER))
    choice = {"type": "any"} if path == _MESSAGES else "required"
    refused = runtime.client.post(path, json=_body(path, tools=_tools(path), tool_choice=choice))
    assert refused.status_code == 502, refused.text
    assert "未按要求调用工具" in refused.text
    assert len(runtime.sent) == 2


def test_named_tool_choice_fails_loudly_after_the_nudge(runtime: Harness) -> None:
    runtime.replies.extend((_PLANS[2], _PLANS[2]))
    tools = [{"type": "function", "name": "run_command", **_RUNNER[0]["function"]}]
    body = _body(
        _RESPONSES,
        tools=tools,
        tool_choice={"type": "function", "name": "run_command"},
    )
    refused = runtime.client.post(_RESPONSES, json=body)
    assert refused.status_code == 502, refused.text
    assert refused.json()["error"]["code"] == "tool_call_required"
    assert len(runtime.sent) == 2


def test_repeated_identical_call_trips_the_circuit_breaker(runtime: Harness) -> None:
    body = _body(
        _CHAT,
        tools=_RUNNER,
        messages=_history([_tool_call(f"call_{index}") for index in range(3)]),
    )
    blocked = runtime.client.post(_CHAT, json=body)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "tool_loop_detected"
    assert not runtime.sent


def test_second_repeat_only_warns_and_still_sends(runtime: Harness) -> None:
    runtime.replies.append(_ANSWER)
    body = _body(
        _CHAT,
        tools=_RUNNER,
        messages=_history([_tool_call(f"call_{index}") for index in range(2)]),
    )
    reply = runtime.client.post(_CHAT, json=body)
    assert reply.is_success, reply.text
    assert len(runtime.sent) == 1
    prompt = runtime.sent[0][0]
    assert "[熔断] 同一调用（相同工具、相同参数）已连续出现 2 次。" in prompt


def test_repeat_limit_can_be_disabled(runtime: Harness) -> None:
    assert runtime.client.put("/api/settings", json={"api": {"tool_repeat_limit": 0}}).is_success
    runtime.replies.append(_ANSWER)
    body = _body(
        _CHAT,
        tools=_RUNNER,
        messages=_history([_tool_call(f"call_{index}") for index in range(4)]),
    )
    reply = runtime.client.post(_CHAT, json=body)
    assert reply.is_success, reply.text
    assert len(runtime.sent) == 1


def test_auto_plan_twice_after_the_nudge_fails_loudly(runtime: Harness) -> None:
    runtime.replies.extend((_PLANS[0], _PLANS[4]))
    reply = runtime.client.post(_CHAT, json=_body(_CHAT, tools=_TOOLS, tool_choice="auto"))
    assert reply.status_code == 502, reply.text
    assert reply.json()["error"]["code"] == "tool_call_required"
    assert len(runtime.sent) == 2


def test_nudge_can_be_disabled(runtime: Harness) -> None:
    assert runtime.client.put("/api/settings", json={"api": {"tool_nudge": False}}).is_success
    runtime.replies.append(_PLANS[0])
    reply = runtime.client.post(_CHAT, json=_body(_CHAT, tools=_TOOLS, tool_choice="auto"))
    assert reply.is_success, reply.text
    assert len(runtime.sent) == 1
    assert reply.json()["choices"][0]["message"]["content"] == _PLANS[0]


def test_repair_that_only_yields_text_still_fails_loudly(runtime: Harness) -> None:
    broken = '<muse_tool name="weather">{"city": 1}</muse_tool>'
    runtime.replies.extend((broken, _ANSWER))
    reply = runtime.client.post(_CHAT, json=_body(_CHAT, tools=_TOOLS, tool_choice="auto"))
    assert reply.status_code == 502, reply.text
    assert reply.json()["error"]["code"] == "invalid_tool_arguments"
    assert len(runtime.sent) == 2
    assert "上轮回复不符合客户端工具协议" in runtime.sent[1][0]
