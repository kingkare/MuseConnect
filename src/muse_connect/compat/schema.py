"""Normalize the supported wire formats before session matching or rendering."""

from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

Protocol = Literal["openai", "anthropic", "responses"]
MuseAction = Literal["retry", "new_session", "manual"]
Role = Literal["system", "developer", "user", "assistant", "tool"]
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_IMAGE_MIME = re.compile(r"image/[a-z0-9][a-z0-9.+-]{0,63}")


class CompatError(Exception):
    def __init__(
        self,
        message: str,
        status: int = 400,
        code: str | None = None,
        *,
        action: MuseAction | None = None,
        param: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = {
            400: "invalid_request_error",
            401: "authentication_error",
            403: "permission_error",
            404: "not_found_error",
            409: "invalid_request_error",
            413: "request_too_large",
            429: "rate_limit_error",
        }.get(status, "api_error")
        self.code = code or self.error_type
        self.action: MuseAction = action or ("retry" if status in {429, 502, 503, 504} else "manual")
        self.param = param
        self.headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}

    def payload(self, protocol: Protocol) -> dict[str, Any]:
        error = {"type": self.error_type, "message": str(self), "muse_action": self.action}
        if self.param is not None:
            error["param"] = self.param
        if protocol == "anthropic":
            return {"type": "error", "error": error}
        if self.status in {404, 413}:
            error["type"] = "invalid_request_error"
        return {"error": {**error, "code": self.code}}


def _invalid_constant(_value: str) -> Any:
    raise ValueError


def _finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError
    return parsed


def load_json(value: str | bytes | bytearray) -> Any:
    return json.loads(value, parse_constant=_invalid_constant, parse_float=_finite_float)


def json_text(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value: Any) -> str:
    return sha256(json_text(value).encode("utf-8")).hexdigest()


def estimate_tokens(characters: int) -> int:
    return max(1, (characters + 3) // 4)


@dataclass(frozen=True, slots=True)
class CompatImage:
    mime_type: str | None  # None means a remote URL, kept only for history matching.
    source: str


@dataclass(frozen=True, slots=True)
class CompatCall:
    id: str
    name: str
    arguments: str  # Canonical JSON when the client supplied a JSON object.


@dataclass(frozen=True, slots=True)
class CompatToolResult:
    call_id: str
    output: str
    name: str = ""
    is_error: bool = False


Part = str | CompatImage | CompatCall | CompatToolResult


@dataclass(frozen=True, slots=True)
class CompatMessage:
    role: Role
    parts: tuple[Part, ...]

    def canonical(self) -> tuple[Role, list[Any]]:
        parts: list[Any] = []
        for part in self.parts:
            if isinstance(part, str):
                if part:
                    parts.append(part)
            elif isinstance(part, CompatImage):
                parts.append(("image", part.mime_type, digest(part.source)))
            elif isinstance(part, CompatCall):
                parts.append(("call", part.id, part.name, part.arguments))
            else:
                parts.append(("result", part.call_id, part.output, part.name, part.is_error))
        return self.role, parts


def messages_hash(messages: tuple[CompatMessage, ...]) -> str:
    return digest([message.canonical() for message in messages])


@dataclass(frozen=True, slots=True)
class CompatTool:
    name: str
    description: str
    schema: dict[str, Any] | bool
    param: str


@dataclass(frozen=True, slots=True)
class ToolChoice:
    mode: Literal["auto", "none", "required"] = "auto"
    name: str = ""


@dataclass(frozen=True, slots=True)
class PromptFiles:
    system: str = ""
    user: str = ""
    context: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CompatRequest:
    protocol: Protocol
    model: str
    messages: tuple[CompatMessage, ...]
    system: str
    tools: tuple[CompatTool, ...]
    tool_choice: ToolChoice
    client_hint: str
    stream: bool
    include_usage: bool
    parallel_tool_calls: bool = True
    context: tuple[str, ...] = ()

    @property
    def leading_system_count(self) -> int:
        return next(
            (i for i, msg in enumerate(self.messages) if msg.role not in {"system", "developer"}),
            len(self.messages),
        )

    @property
    def system_hash(self) -> str:
        return digest((self.system, messages_hash(self.messages[: self.leading_system_count])))


@dataclass(frozen=True, slots=True)
class CompatResult:
    parts: tuple[str | CompatCall, ...]
    input_tokens: int
    output_tokens: int

    @property
    def text(self) -> str:
        return "".join(part for part in self.parts if isinstance(part, str))

    @property
    def calls(self) -> list[CompatCall]:
        return [part for part in self.parts if isinstance(part, CompatCall)]


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CompatError(f"{field} 须为 JSON 对象。")
    return value


def _array(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise CompatError(f"{field} 须为数组。")
    return value


def _text(value: Any, field: str, *, optional: bool = False) -> str:
    if value is None and optional:
        return ""
    if not isinstance(value, str):
        raise CompatError(f"{field} 须为字符串。")
    return value


def _flag(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise CompatError(f"{field} 须为布尔值。")
    return value


def _named_tool(value: Any) -> str:
    if not isinstance(value, str) or not _TOOL_NAME.fullmatch(value):
        raise CompatError("工具名称须为 1 至 128 个字母、数字、连字符或下划线。")
    return value


def _arguments(value: Any) -> str:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return json_text(decoded) if isinstance(decoded, dict) else value
        except (ValueError, RecursionError):
            return value
    return json_text(_object(value, "工具参数"))


def _inline_image(mime: str, data: str) -> CompatImage:
    mime = mime.lower()
    try:
        if _IMAGE_MIME.fullmatch(mime) and data and base64.b64decode(data, validate=True):
            return CompatImage(mime, data)
    except ValueError:
        pass
    raise CompatError("图片须包含有效的图片类型和 Base64 数据。")


def _url_image(url: str) -> CompatImage:
    if not url.lower().startswith("data:"):
        return CompatImage(None, url)
    meta, comma, data = url[5:].partition(",")
    mime, semi, encoding = meta.partition(";")
    if not (comma and semi and encoding.lower() == "base64"):
        raise CompatError("图片 data URL 须使用 Base64 编码。")
    return _inline_image(mime, data)


def _image(block: dict[str, Any], kind: str) -> CompatImage:
    if kind == "image":
        source = _object(block.get("source"), "图片来源")
        if source.get("type") == "base64":
            return _inline_image(
                _text(source.get("media_type"), "图片类型"), _text(source.get("data"), "图片数据")
            )
        if source.get("type") == "url":
            return _url_image(_text(source.get("url"), "图片 URL"))
        raise CompatError("请选择 Base64 图片或图片 URL。")
    url = block.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    return _url_image(_text(url, "图片 URL"))


def _result_parts(
    value: Any, call_id: str, name: str = "", *, is_error: bool = False
) -> list[Part]:
    parts = _content(value)
    if any(not isinstance(part, (str, CompatImage)) for part in parts):
        raise CompatError("工具结果仅支持文本和图片。")
    output = "\n".join(part for part in parts if isinstance(part, str))
    return [
        CompatToolResult(call_id, output, name, is_error),
        *(part for part in parts if isinstance(part, CompatImage)),
    ]


def _content(value: Any, *, optional: bool = False, tool_blocks: bool = False) -> list[Part]:
    if isinstance(value, str):
        return [value] if value else []
    if value is None and optional:
        return []
    parts: list[Part] = []
    for item in _array(value, "消息内容"):
        block = _object(item, "消息内容块")
        kind = block.get("type")
        if kind in ("text", "input_text", "output_text"):
            if text := _text(block.get("text"), "消息文本"):
                parts.append(text)
        elif kind in ("image_url", "input_image", "image"):
            parts.append(_image(block, kind))
        elif tool_blocks and kind in ("thinking", "redacted_thinking"):
            continue
        elif tool_blocks and kind == "tool_use":
            parts.append(
                CompatCall(
                    _text(block.get("id"), "工具调用 ID"),
                    _named_tool(block.get("name")),
                    json_text(_object(block.get("input"), "工具参数")),
                )
            )
        elif tool_blocks and kind == "tool_result":
            parts.extend(
                _result_parts(
                    block.get("content", ""),
                    _text(block.get("tool_use_id"), "工具调用 ID"),
                    is_error=_flag(block.get("is_error", False), "is_error"),
                )
            )
        else:
            raise CompatError("消息包含暂未支持的内容类型。")
    return parts


def _message(data: dict[str, Any], protocol: Protocol) -> CompatMessage:
    role = data.get("role")
    if role in ("system", "developer", "user", "assistant", "tool"):
        if protocol == "anthropic" and role not in ("system", "user", "assistant"):
            raise CompatError("请检查消息角色。")
    else:
        raise CompatError("请检查消息角色。")
    content = data.get("content")
    if role == "tool":
        parts = _result_parts(
            content,
            _text(data.get("tool_call_id"), "工具调用 ID"),
            _text(data.get("name"), "工具名称", optional=True),
        )
    else:
        parts = _content(content, optional=role == "assistant", tool_blocks=protocol == "anthropic")
    if protocol == "openai" and role == "assistant" and data.get("tool_calls") is not None:
        for call in _array(data["tool_calls"], "tool_calls"):
            call = _object(call, "工具调用")
            function = _object(call.get("function"), "工具函数")
            parts.append(
                CompatCall(
                    _text(call.get("id"), "工具调用 ID"),
                    _named_tool(function.get("name")),
                    _arguments(function.get("arguments")),
                )
            )
    return CompatMessage(role, tuple(parts))


def _responses_input(value: Any) -> tuple[CompatMessage, ...]:
    if isinstance(value, str):
        return (CompatMessage("user", (value,) if value else ()),)
    messages = []
    for item in _array(value, "input"):
        data = _object(item, "输入项")
        kind = data.get("type", "message")
        if kind == "message":
            messages.append(_message(data, "responses"))
        elif kind == "function_call":
            messages.append(
                CompatMessage(
                    "assistant",
                    (
                        CompatCall(
                            _text(data.get("call_id"), "工具调用 ID"),
                            _named_tool(data.get("name")),
                            _arguments(data.get("arguments")),
                        ),
                    ),
                )
            )
        elif kind == "function_call_output":
            messages.append(
                CompatMessage(
                    "tool",
                    tuple(
                        _result_parts(data.get("output"), _text(data.get("call_id"), "工具调用 ID"))
                    ),
                )
            )
        elif kind != "reasoning":
            raise CompatError("input 包含暂未支持的输入类型。")
    return tuple(messages)


def _parse_tools(value: Any, protocol: Protocol) -> tuple[CompatTool, ...]:
    tools = []
    names: set[str] = set()
    for i, item in enumerate(_array(value, "tools")):
        data = _object(item, "工具定义")
        if protocol == "responses" and data.get("type") != "function":
            continue  # Hosted tools have no local representation.
        if protocol == "openai":
            if data.get("type") != "function":
                raise CompatError("tools 仅支持 function 工具。")
            data = _object(data.get("function"), "工具函数")
        if protocol == "anthropic" and data.get("type", "custom") != "custom":
            continue
        name = _named_tool(data.get("name"))
        if name in names:
            raise CompatError("工具名称须唯一。", code="duplicate_tool_name")
        names.add(name)
        field = "input_schema" if protocol == "anthropic" else "parameters"
        param = f"tools[{i}].{'function.' if protocol == 'openai' else ''}{field}"
        schema = data.get(field)
        if schema is not None and not isinstance(schema, (dict, bool)):
            raise CompatError("工具 JSON Schema 须为对象或布尔值。", code="invalid_tool_schema", param=param)
        tools.append(
            CompatTool(
                name,
                _text(data.get("description"), "工具描述", optional=True),
                {} if schema is None else schema,
                param,
            )
        )
    return tuple(tools)


def _tool_choice(value: Any, tools: tuple[CompatTool, ...]) -> ToolChoice:
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in ("tool", "function"):
            function = _object(value.get("function", value), "指定工具")
            name = _named_tool(function.get("name"))
            if all(tool.name != name for tool in tools):
                raise CompatError("tool_choice 须指定 tools 中的工具。")
            return ToolChoice("required", name)
        value = kind
    if value is None or value == "auto":
        return ToolChoice()
    if value == "none":
        return ToolChoice("none")
    if value in ("any", "required") and tools:
        return ToolChoice("required")
    raise CompatError("请检查 tool_choice 和 tools。")


def parse_request(
    body: dict[str, Any], protocol: Protocol, files: PromptFiles = PromptFiles()
) -> CompatRequest:
    model = _text(body.get("model"), "model")
    if not model.strip() or len(model) > 200:
        raise CompatError("请填写有效的 model。")
    if protocol == "responses":
        system = _text(body.get("instructions"), "instructions", optional=True)
        messages = _responses_input(body.get("input", [] if files.user else None))
    else:
        system = ""
        if protocol == "anthropic":
            parts = _content(body.get("system"), optional=True)
            if not all(isinstance(part, str) for part in parts):
                raise CompatError("system 仅支持文本。")
            system = "\n".join(part for part in parts if isinstance(part, str))
        messages = tuple(
            _message(_object(item, "消息"), protocol)
            for item in _array(body.get("messages", [] if files.user else None), "messages")
        )
    if files.system:
        system = "\n\n".join(filter(None, (files.system, system)))
    if files.user:
        if messages and messages[-1].role == "user":
            messages = (*messages[:-1], CompatMessage("user", (*messages[-1].parts, files.user)))
        else:
            messages = (*messages, CompatMessage("user", (files.user,)))
    if not any(msg.parts and msg.role not in {"system", "developer"} for msg in messages):
        raise CompatError("请提供至少一条消息。")
    metadata = body.get("metadata")
    hint = (
        metadata.get("user_id")
        if protocol == "anthropic" and isinstance(metadata, dict)
        else body.get("user")
    )
    tools = _parse_tools([] if body.get("tools") is None else body["tools"], protocol)
    options = body.get("stream_options")
    stream = body.get("stream")
    choice = body.get("tool_choice")
    if protocol == "anthropic":
        parallel = not (
            isinstance(choice, dict)
            and _flag(choice.get("disable_parallel_tool_use", False), "disable_parallel_tool_use")
        )
    else:
        parallel = _flag(body.get("parallel_tool_calls", True), "parallel_tool_calls")
    return CompatRequest(
        protocol,
        model,
        messages,
        system,
        tools,
        _tool_choice(choice, tools),
        hint if isinstance(hint, str) else "",
        False if stream is None else _flag(stream, "stream"),
        isinstance(options, dict) and options.get("include_usage") is True,
        parallel,
        files.context,
    )
