"""Render one normalized result as JSON or protocol-native SSE."""

from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import count
from time import time
from typing import Any
from uuid import uuid4

from muse_connect.compat.schema import CompatCall, CompatError, CompatRequest, CompatResult

_DELTA_CHARS = 160
_RESPONSE_PREFIX = {"openai": "chatcmpl-", "anthropic": "msg_", "responses": "resp_"}


def _sse(data: dict[str, Any], event: str = "") -> str:
    header = f"event: {event}\n" if event else ""
    return header + "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def _event(event: str, **data: Any) -> str:
    return _sse({"type": event, **data}, event)


def _deltas(text: str) -> Iterator[str]:
    for i in range(0, len(text), _DELTA_CHARS):
        yield text[i : i + _DELTA_CHARS]


def _openai_call(call: CompatCall) -> dict[str, Any]:
    return {
        "id": call.id,
        "type": "function",
        "function": {"name": call.name, "arguments": call.arguments},
    }


def _claude_block(part: str | CompatCall) -> dict[str, Any]:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    return {
        "type": "tool_use",
        "id": part.id,
        "name": part.name,
        "input": json.loads(part.arguments),
    }


def _responses_item(part: str | CompatCall) -> dict[str, Any]:
    if isinstance(part, str):
        return {
            "id": "msg_" + uuid4().hex,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": part, "annotations": [], "logprobs": []}],
        }
    return {
        "id": "fc_" + uuid4().hex,
        "type": "function_call",
        "status": "completed",
        "call_id": part.id,
        "name": part.name,
        "arguments": part.arguments,
    }


def _chat_usage(result: CompatResult) -> dict[str, int]:
    return {
        "prompt_tokens": result.input_tokens,
        "completion_tokens": result.output_tokens,
        "total_tokens": result.input_tokens + result.output_tokens,
    }


class WireResponse:
    def __init__(self, request: CompatRequest, conversation_id: str | None = None) -> None:
        self.request = request
        self.conversation = {"conversation_id": conversation_id} if conversation_id is not None else {}
        self.id = _RESPONSE_PREFIX[request.protocol] + uuid4().hex
        self.created = int(time())
        self._sequence = count()

    def json(self, result: CompatResult) -> dict[str, Any]:
        if self.request.protocol == "anthropic":
            return self._claude_message(
                content=[_claude_block(part) for part in result.parts],
                stop_reason="tool_use" if result.calls else "end_turn",
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )
        if self.request.protocol == "responses":
            return self._response([_responses_item(part) for part in result.parts], result)
        message: dict[str, Any] = {"role": "assistant", "content": result.text}
        if result.calls:
            message.update(
                content=result.text or None,
                tool_calls=[_openai_call(call) for call in result.calls],
            )
        return {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.request.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if result.calls else "stop",
                }
            ],
            "usage": _chat_usage(result),
            **self.conversation,
        }

    def opening(self, input_tokens: int) -> str:
        if self.request.protocol == "anthropic":
            return _event("message_start", message=self._claude_message(input_tokens=input_tokens))
        if self.request.protocol == "responses":
            return self._response_event("response.created", response=self._response([]))
        return self._chat_chunk({"role": "assistant", "content": ""})

    def keep_alive(self) -> str:
        return _event("ping") if self.request.protocol == "anthropic" else ": keep-alive\n\n"

    def error(self, error: CompatError) -> str:
        if self.request.protocol == "responses":
            return self._response_event(
                "error", code=error.code, message=str(error), param=error.param, muse_action=error.action
            )
        return _sse(error.payload(self.request.protocol), "error")

    def completion(self, result: CompatResult) -> Iterator[str]:
        if self.request.protocol == "anthropic":
            yield from self._claude_stream(result)
        elif self.request.protocol == "responses":
            yield from self._responses_stream(result)
        else:
            yield from self._chat_stream(result)

    def _chat_chunk(
        self,
        delta: dict[str, Any] | None = None,
        *,
        finish_reason: str | None = None,
        usage: dict[str, int] | None = None,
    ) -> str:
        chunk = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.request.model,
            "choices": []
            if delta is None
            else [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if self.request.include_usage:
            chunk["usage"] = usage
        if finish_reason is not None or usage is not None:
            chunk.update(self.conversation)
        return _sse(chunk)

    def _chat_stream(self, result: CompatResult) -> Iterator[str]:
        for text in _deltas(result.text):
            yield self._chat_chunk({"content": text})
        for index, call in enumerate(result.calls):
            initial = _openai_call(call)
            initial["function"]["arguments"] = ""
            yield self._chat_chunk({"tool_calls": [{"index": index, **initial}]})
            for arguments in _deltas(call.arguments):
                yield self._chat_chunk(
                    {"tool_calls": [{"index": index, "function": {"arguments": arguments}}]}
                )
        yield self._chat_chunk({}, finish_reason="tool_calls" if result.calls else "stop")
        if self.request.include_usage:
            yield self._chat_chunk(usage=_chat_usage(result))
        yield "data: [DONE]\n\n"

    def _claude_message(
        self,
        *,
        input_tokens: int,
        content: list[dict[str, Any]] | None = None,
        stop_reason: str | None = None,
        output_tokens: int = 0,
    ) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "message",
            "role": "assistant",
            "content": content or [],
            "model": self.request.model,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            **self.conversation,
        }

    def _claude_stream(self, result: CompatResult) -> Iterator[str]:
        for index, part in enumerate(result.parts):
            block = _claude_block(part)
            if isinstance(part, str):
                yield _event(
                    "content_block_start", index=index, content_block={**block, "text": ""}
                )
                for text in _deltas(part):
                    yield _event(
                        "content_block_delta",
                        index=index,
                        delta={"type": "text_delta", "text": text},
                    )
            else:
                yield _event(
                    "content_block_start", index=index, content_block={**block, "input": {}}
                )
                for arguments in _deltas(part.arguments):
                    yield _event(
                        "content_block_delta",
                        index=index,
                        delta={"type": "input_json_delta", "partial_json": arguments},
                    )
            yield _event("content_block_stop", index=index)
        yield _event(
            "message_delta",
            delta={
                "stop_reason": "tool_use" if result.calls else "end_turn",
                "stop_sequence": None,
            },
            usage={"input_tokens": result.input_tokens, "output_tokens": result.output_tokens},
        )
        yield _event("message_stop", **self.conversation)

    def _response(
        self, output: list[dict[str, Any]], result: CompatResult | None = None
    ) -> dict[str, Any]:
        choice = self.request.tool_choice
        return {
            "id": self.id,
            "object": "response",
            "created_at": self.created,
            "status": "completed" if result is not None else "in_progress",
            "model": self.request.model,
            "output": output,
            "error": None,
            "incomplete_details": None,
            "instructions": None,
            "metadata": {},
            "parallel_tool_calls": self.request.parallel_tool_calls,
            "tool_choice": {"type": "function", "name": choice.name}
            if choice.name
            else choice.mode,
            "tools": [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.schema,
                    "strict": False,
                }
                for tool in self.request.tools
            ],
            "usage": None
            if result is None
            else {
                "input_tokens": result.input_tokens,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": result.output_tokens,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": result.input_tokens + result.output_tokens,
            },
            **self.conversation,
        }

    def _response_event(self, event: str, **data: Any) -> str:
        return _event(event, sequence_number=next(self._sequence), **data)

    def _responses_stream(self, result: CompatResult) -> Iterator[str]:
        output = [_responses_item(part) for part in result.parts]
        for index, item in enumerate(output):
            event_data = {"output_index": index, "item_id": item["id"]}
            if item["type"] == "message":
                start = {**item, "status": "in_progress", "content": []}
                yield self._response_event(
                    "response.output_item.added", output_index=index, item=start
                )
                part = item["content"][0]
                content = {**event_data, "content_index": 0}
                yield self._response_event(
                    "response.content_part.added", **content, part={**part, "text": ""}
                )
                for text in _deltas(part["text"]):
                    yield self._response_event(
                        "response.output_text.delta", **content, delta=text, logprobs=[]
                    )
                yield self._response_event(
                    "response.output_text.done", **content, text=part["text"], logprobs=[]
                )
            else:
                start = {**item, "status": "in_progress", "arguments": ""}
                yield self._response_event(
                    "response.output_item.added", output_index=index, item=start
                )
                for arguments in _deltas(item["arguments"]):
                    yield self._response_event(
                        "response.function_call_arguments.delta", **event_data, delta=arguments
                    )
                yield self._response_event(
                    "response.function_call_arguments.done",
                    **event_data,
                    arguments=item["arguments"],
                    name=item["name"],
                )
            yield self._response_event("response.output_item.done", output_index=index, item=item)
        yield self._response_event("response.completed", response=self._response(output, result))
