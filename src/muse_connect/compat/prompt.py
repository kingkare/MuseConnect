"""Flatten API history and translate Muse's text tool protocol."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from uuid import uuid4

from jsonschema.protocols import Validator

from muse_connect.acp.parser import StreamingToolParser
from muse_connect.compat.audit import redacted_log
from muse_connect.compat.schema import (
    CompatCall,
    CompatError,
    CompatImage,
    CompatMessage,
    CompatRequest,
    CompatResult,
    CompatToolResult,
    digest,
    estimate_tokens,
    json_text,
)
from muse_connect.compat.tool_validation import InvalidToolReply, violations
from muse_connect.models import Attachment, AttachmentKind

_TRUNCATED = "[部分上下文已截断]"
_TOOL_TRUNCATED = "\n[工具输出已截断]"
_RESULT_LIMIT = 12_000
_NO_TOOLS = "本轮没有可用的客户端工具；请直接用文本回复。"
_TOOL_END = "</muse_tool>"
TOOL_NUDGE = (
    "上一轮你只输出了说明文字，没有产生任何工具调用。本轮请不要复述计划或开场白："
    '如果完成任务需要调用工具，立即输出 <muse_tool name="NAME">JSON_OBJECT</muse_tool>；'
    "只有确实无需任何工具时才用文本回答。"
)
_REPEAT_HINT = (
    "\n[熔断] 同一调用（相同工具、相同参数）已连续出现 {count} 次。"
    "原样重复不会带来新信息：请换参数、换命令，或直接用文本说明阻塞点。"
)
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
_PLAN_ONLY = re.compile(
    r"(?:\bI(?:'ll| will| am going to)\b|\bI'm going to\b|\bLet me\b"
    r"|\b(?:Checking|Creating|Updating|Writing|Reading|Running|Searching"
    r"|Looking|Loading|Applying|Verifying|Inspecting)\b"
    r"|我先|我来|我这就|让我|接下来|现在开始|将要|即将)"
)
_PLAN_LIMIT = 1200
_LOG = logging.getLogger(__name__)


def looks_like_plan(text: str) -> bool:
    """Whether a reply with no tool call reads as an announcement instead of an answer."""
    body = text.strip()
    if not body or len(body) > _PLAN_LIMIT or "```" in body:
        return False
    return _PLAN_ONLY.search(body) is not None


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    request: CompatRequest
    enabled: bool
    validators: dict[str, Validator] = field(default_factory=dict)

    @property
    def names(self) -> set[str]:
        if not self.enabled or self.request.tool_choice.mode == "none":
            return set()
        choice = self.request.tool_choice.name
        return {tool.name for tool in self.request.tools if not choice or tool.name == choice}

    @property
    def action_expected(self) -> bool:
        """Whether the client sent tools and no tool has run yet in this task."""
        if not self.names:
            return False
        return not any(
            isinstance(part, CompatToolResult)
            for message in self.request.messages
            for part in message.parts
        )

    @property
    def requires_call(self) -> bool:
        """Whether tool_choice demands a call that the reply must contain."""
        if not self.names:
            return False
        choice = self.request.tool_choice
        return bool(choice.name) or choice.mode == "required"

    def preamble(self) -> str:
        names = self.names
        if not names:
            return ""
        lines = [
            "客户端工具（以本轮清单为准）：调用工具时，使用以下格式并提供有效的 JSON 对象：",
            '<muse_tool name="NAME">JSON_OBJECT</muse_tool>',
            "工具调用须为纯文本，放在 Markdown 代码块之外。等待客户端返回实际结果，切勿编造工具输出。",
        ]
        if self.request.tool_choice.name:
            lines.append(f"本轮必须调用 {self.request.tool_choice.name}。")
        elif self.request.tool_choice.mode == "required":
            lines.append("本轮必须调用至少一个工具。")
        else:
            lines.append(
                "需要动手时必须直接调用工具，不要只回复计划、开场白或将要做什么；"
                "工具尚未执行前，不要声称已经创建、修改或运行了任何东西。"
            )
        if not self.request.parallel_tool_calls:
            lines.append("本轮最多调用一个工具。")
        for tool in self.request.tools:
            if tool.name not in names:
                continue
            lines.append(
                f"- {tool.name}: {tool.description}\n  JSON Schema: {json_text(tool.schema)}"
            )
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class PromptChunk:
    text: str
    attachments: tuple[Attachment, ...] = ()
    essential: bool = False
    preamble: bool = False

    def shortened(self, limit: int) -> PromptChunk | None:
        if self.attachments or self.preamble:
            return None
        label, newline, body = self.text.partition("\n")
        room = limit - len(label) - len(newline)
        if newline and room > 0:
            return PromptChunk(label + newline + body[:room])
        return None


def _call_streaks(messages: tuple[CompatMessage, ...]) -> dict[str, int]:
    """Map each tool result to how many identical calls ran in a row before it."""
    arguments: dict[str, tuple[str, str]] = {}
    streaks: dict[str, int] = {}
    previous: tuple[str, str] | None = None
    count = 0
    for message in messages:
        for part in message.parts:
            if isinstance(part, CompatCall):
                arguments[part.id] = (part.name, part.arguments)
                continue
            if not isinstance(part, CompatToolResult):
                continue
            key = arguments.get(part.call_id) or (part.name, "")
            count = count + 1 if key == previous else 1
            previous = key
            streaks[part.call_id] = count
    return streaks


def _format_result(
    result: CompatToolResult, tool_names: dict[str, str], streak: int = 0
) -> str:
    status = "ERROR" if result.is_error else "OK"
    name = result.name or tool_names.get(result.call_id, "tool")
    output = result.output or "（无输出）"
    if len(output) > _RESULT_LIMIT:
        output = output[: _RESULT_LIMIT - len(_TOOL_TRUNCATED)] + _TOOL_TRUNCATED
    hint = _REPEAT_HINT.format(count=streak) if streak > 1 else ""
    return f"[{status}] {name} ({result.call_id})\n{output}{hint}"


def _render_message(
    message: CompatMessage,
    tool_names: dict[str, str],
    image_count: int,
    *,
    essential: bool,
    streaks: dict[str, int] | None = None,
) -> tuple[list[PromptChunk], int]:
    chunks: list[PromptChunk] = []
    text: list[str] = []
    attachments: list[Attachment] = []

    def flush() -> None:
        if text:
            chunks.append(
                PromptChunk(f"{message.role}:\n" + "\n".join(text), tuple(attachments), essential)
            )
            text.clear()
            attachments.clear()

    for part in message.parts:
        if isinstance(part, str):
            text.append(part)
        elif isinstance(part, CompatToolResult):
            flush()
            chunks.append(
                PromptChunk(_format_result(part, tool_names, (streaks or {}).get(part.call_id, 0)))
            )
        elif isinstance(part, CompatCall):
            tool_names[part.id] = part.name
            text.append(f"[调用工具] {part.name} ({part.id})\n{part.arguments}")
        elif part.mime_type is None:
            text.append("[已略过远程图片，请改用 Base64 图片。]")
        else:
            image_count += 1
            filename = f"image-{image_count}.{_EXTENSIONS.get(part.mime_type, 'bin')}"
            attachments.append(
                Attachment(
                    kind=AttachmentKind.IMAGE,
                    data_b64=part.source,
                    mime_type=part.mime_type,
                    filename=filename,
                )
            )
            text.append(f"[图片附件：{filename}]")
    flush()
    return chunks, image_count


@dataclass(slots=True)
class Transcript:
    request: CompatRequest
    policy: ToolPolicy
    system: list[PromptChunk] = field(init=False, default_factory=list)
    messages: list[list[PromptChunk]] = field(init=False, default_factory=list)
    streaks: dict[str, int] = field(init=False, default_factory=dict)
    preamble: str = field(init=False)

    def __post_init__(self) -> None:
        self.preamble = self.policy.preamble()
        self.streaks = _call_streaks(self.request.messages)
        if self.request.system:
            self.system.append(PromptChunk(f"system:\n{self.request.system}"))
        first = self.request.leading_system_count
        latest_user = next(
            (
                i
                for i in range(len(self.request.messages) - 1, -1, -1)
                if self.request.messages[i].role == "user"
                and any(
                    isinstance(part, (str, CompatImage)) for part in self.request.messages[i].parts
                )
            ),
            -1,
        )
        tool_names: dict[str, str] = {}
        image_count = 0
        for i, message in enumerate(self.request.messages):
            chunks, image_count = _render_message(
                message,
                tool_names,
                image_count,
                essential=i == latest_user,
                streaks=self.streaks,
            )
            self.messages.append(chunks)
            if i < first:
                self.system.extend(chunks)

    @property
    def tools_hash(self) -> str:
        return digest(self.preamble)

    @property
    def max_repeat(self) -> int:
        """Longest chain of identical failing tool calls present in the history."""
        return max(self.streaks.values(), default=0)

    def _full(self, *, reset_tools: bool = False) -> list[PromptChunk]:
        first = self.request.leading_system_count
        preamble = self.preamble or (_NO_TOOLS if reset_tools else "")
        tools = [PromptChunk(preamble, preamble=True)] if preamble else []
        return [
            *self.system,
            *tools,
            *self._message_chunks(first),
        ]

    def _message_chunks(self, start: int) -> list[PromptChunk]:
        chunks = [chunk for group in self.messages[start:-1] for chunk in group]
        if start < len(self.messages):
            chunks.extend(PromptChunk(f"context:\n{text}") for text in self.request.context)
            chunks.extend(self.messages[-1])
        return chunks

    def input_tokens(self) -> int:
        chunks = self._full()
        return estimate_tokens(
            sum(len(chunk.text) for chunk in chunks) + 2 * max(0, len(chunks) - 1)
        )

    def payload(
        self,
        limit: int,
        *,
        start: int | None,
        tools_changed: bool = False,
        system_changed: bool = False,
    ) -> tuple[str, list[Attachment]]:
        if start is None:
            chunks = self._full(reset_tools=tools_changed)
        else:
            chunks = self._message_chunks(start)
            if not chunks:
                raise CompatError("请提供新的用户消息或工具结果。")
            if tools_changed:
                chunks.insert(0, PromptChunk(self.preamble or _NO_TOOLS, preamble=True))
            if system_changed:
                chunks[:0] = self.system
        if sum(len(chunk.text) + 2 for chunk in chunks) - 2 > limit:
            chunks = _fit(chunks, limit)
        return "\n\n".join(chunk.text for chunk in chunks), [
            attachment for chunk in chunks for attachment in chunk.attachments
        ]


def _fit(chunks: list[PromptChunk], limit: int) -> list[PromptChunk]:
    # Keep the latest user message intact, then the tool contract if it fits,
    # then as much recent context as possible. Emit the retained blocks in order.
    remaining = limit - len(_TRUNCATED)
    kept: dict[int, PromptChunk] = {}
    for i, chunk in enumerate(chunks):
        if chunk.essential:
            kept[i] = chunk
            remaining -= len(chunk.text) + 2
    if remaining < 0:
        raise CompatError("最新用户消息及截断提示超出发送上限，请拆分消息后重试。")
    for i, chunk in enumerate(chunks):
        if chunk.preamble and len(chunk.text) + 2 <= remaining:
            kept[i] = chunk
            remaining -= len(chunk.text) + 2
    for i in range(len(chunks) - 1, -1, -1):
        if i in kept or remaining <= 2:
            continue
        chunk = chunks[i]
        if len(chunk.text) + 2 <= remaining:
            kept[i] = chunk
            remaining -= len(chunk.text) + 2
        elif shortened := chunk.shortened(remaining - 2):
            kept[i] = shortened
            remaining = 0
    return [PromptChunk(_TRUNCATED), *(kept[i] for i in sorted(kept))]


def parse_reply(text: str, policy: ToolPolicy, input_tokens: int) -> CompatResult:
    allowed = policy.names
    output_tokens = estimate_tokens(len(text))
    if not allowed:
        return CompatResult((text,), input_tokens, output_tokens)
    parser = StreamingToolParser()
    parts: list[str | CompatCall] = []
    issues: list[str] = []
    accepted = 0
    dropped = False

    def append_text(value: str) -> None:
        if value:
            if parts and isinstance(parts[-1], str):
                parts[-1] += value
            else:
                parts.append(value)

    prefix = "toolu_" if policy.request.protocol == "anthropic" else "call_"
    # Feed up to each closing tag so the parser's separated calls and text
    # can be put back in wire order, including any rejected tags.
    sections = text.split(_TOOL_END)
    for i, section in enumerate(sections):
        parsed = parser.feed(section + (_TOOL_END if i < len(sections) - 1 else ""))
        append_text(parsed.visible_text)
        for call in parsed.tool_calls:
            if call.name not in allowed:
                append_text(call.raw)
                continue
            broken = (
                "_parse_error" in call.arguments
                and call.arguments.get("_raw") == call.raw.partition(">")[2][: -len(_TOOL_END)]
            )
            arguments = None
            if not broken:
                try:
                    arguments = json_text(call.arguments)
                    arguments.encode("utf-8")
                except (ValueError, RecursionError):
                    arguments = None
            validator = policy.validators.get(call.name)
            if arguments is None and validator is None:
                append_text(call.raw)
                continue
            if accepted and not policy.request.parallel_tool_calls:
                dropped = True
                continue
            accepted += 1
            failures = (
                ["参数须为有效的 JSON 对象"] if arguments is None
                else violations(validator, call.arguments) if validator is not None
                else []
            )
            if failures:
                issues.append(f"第 {accepted} 个调用：{'、'.join(failures)}。")
            elif arguments is not None:
                parts.append(CompatCall(prefix + uuid4().hex, call.name, arguments))
    append_text(parser.flush().visible_text)
    if dropped:
        redacted_log(_LOG, logging.INFO, "已丢弃超出单次工具调用限制的调用。", policy.request.protocol)
    if issues:
        raise InvalidToolReply(issues)
    return CompatResult(tuple(parts) or ("",), input_tokens, output_tokens)


def assistant_history(result: CompatResult, request: CompatRequest) -> tuple[CompatMessage, ...]:
    if request.protocol == "openai":
        return (CompatMessage("assistant", (result.text, *result.calls)),)
    if request.protocol == "responses":
        return tuple(CompatMessage("assistant", (part,)) for part in result.parts)
    return (CompatMessage("assistant", result.parts),)
