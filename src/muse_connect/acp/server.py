"""MuseConnect's ACP v1 agent. The only stdio output is SDK JSON-RPC."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Any, cast
from uuid import uuid4

import acp
from acp import schema as s
from acp.connection import StreamDirection, StreamEvent
from pydantic import BaseModel, ValidationError

from muse_connect import __version__
from muse_connect.acp.background import BackgroundShellManager
from muse_connect.acp.context import (
    HANDOFF_CHARS,
    HISTORY_ENTRY_CHARS,
    HISTORY_TURNS,
    AcpSessionRecord,
    AcpSessionStore,
    AcpThreadRegistry,
    HistoryTurn,
    SessionMode,
    WarmThreadPool,
    build_fallback_handoff,
    expand_prompt_blocks,
    extract_prompt_attachments,
    load_project_instructions,
    should_compact,
)
from muse_connect.acp.mcp_hub import McpHub
from muse_connect.acp.parser import ParseChunk, ParsedToolCall, StreamingToolParser
from muse_connect.acp.prompts import (
    CONTINUE_PLAN_PROMPT,
    LOCAL_TOOLS,
    build_cloud_muse_prompt,
    build_compaction_prompt,
    build_local_coding_prompt,
    format_tool_result_message,
)
from muse_connect.acp.security import ApprovalMode, SandboxError, SecurityPolicy
from muse_connect.acp.tools import LocalToolbox, ToolExecutionResult
from muse_connect.acp.transport import (
    USER_REQUEST_SEPARATOR,
    AcpMuseTransport,
    DeltaCallback,
    LocalMuseAcpTransport,
    RemoteBridgeAcpTransport,
    load_acp_proxy_policy,
)
from muse_connect.config import Settings
from muse_connect.models import Attachment, MuseReply, utc_now
from muse_connect.muse.base import MuseAuthError, MuseError, MuseGatewayError
from muse_connect.proxy import ProxyManager, ProxyRequiredError, ProxyValidationError

log = logging.getLogger(__name__)
MODES = ("local_coding", "cloud_muse")
APPROVAL_MODES = ("ask", "read_only", "auto")
MAX_TOOL_ROUNDS = 25
MAX_CALLS_PER_ROUND = 12
MAX_TOOL_BATCH_CHARS = 32_000
MAX_PLAN_ENTRIES = 50
MAX_DIFF_FILE_BYTES = 128 * 1024

_MODES = (
    s.SessionMode(
        id="local_coding", name="Local coding", description="Use editor workspace tools."
    ),
    s.SessionMode(id="cloud_muse", name="Cloud Muse", description="Talk to Muse directly."),
)
_COMMANDS = {
    "status": "Show session, mode and context usage.",
    "mode": "Show or switch the session mode.",
    "compact": "Continue in a fresh thread with a handoff.",
    "clear": "Start a fresh thread and discard the current context.",
    "memory": "Show project instructions; use reload to refresh them.",
    "sessions": "List saved sessions for this workspace.",
    "shells": "List this session's background shells.",
    "clear-pool": "Replace idle prewarmed threads.",
    "help": "List commands and local tools.",
}
_COMMAND_HINTS = {"mode": "local_coding | cloud_muse", "memory": "reload"}
_TOOL_KINDS: dict[str, s.ToolKind] = {
    "list_files": "read",
    "read_file": "read",
    "search_files": "search",
    "glob_files": "search",
    "write_file": "edit",
    "edit_file": "edit",
    "run_shell": "execute",
    "shell_output": "read",
    "kill_shell": "execute",
    "web_fetch": "fetch",
}
_WRITE_TOOLS = {"write_file", "edit_file"}
_PERMISSIONS: list[s.PermissionOptionKind] = [
    "allow_once",
    "allow_always",
    "reject_once",
    "reject_always",
]

McpServer = s.HttpMcpServer | s.SseMcpServer | s.AcpMcpServer | s.McpServerStdio
PromptBlock = (
    s.TextContentBlock
    | s.ImageContentBlock
    | s.AudioContentBlock
    | s.ResourceContentBlock
    | s.EmbeddedResourceContentBlock
)
SessionUpdate = (
    s.AgentMessageChunk
    | s.AvailableCommandsUpdate
    | s.CurrentModeUpdate
    | s.AgentPlanUpdate
    | s.ToolCallStart
    | s.ToolCallProgress
)
ToolContent = s.ContentToolCallContent | s.FileEditToolCallContent


class _PlanChange(BaseModel):
    steps: list[s.PlanEntry]


class _TaskDone(BaseModel):
    summary: str
    modified_files: list[str]


@dataclass
class AcpSessionState:
    record: AcpSessionRecord
    policy: SecurityPolicy
    background: BackgroundShellManager
    toolbox: LocalToolbox
    mcp: McpHub
    instructions: str = ""
    instruction_paths: list[str] = field(default_factory=list)
    fetch_blocked: str = ""
    bootstrapped: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    operation: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn: asyncio.Task[s.StopReason] | None = None
    approvals: dict[tuple[str, str], bool] = field(default_factory=dict)

    @property
    def cwd(self) -> Path:
        return Path(self.record.cwd)

    @property
    def id(self) -> str:
        return self.record.session_id


def _workspace(cwd: str) -> Path:
    try:
        candidate = Path(cwd).expanduser()
        if candidate.is_absolute() and candidate.is_dir():
            return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        pass
    raise acp.RequestError.invalid_params(
        {"message": "Choose an existing absolute workspace directory."}
    )


def _setting(value: str, *, choices: tuple[str, ...], name: str) -> str:
    if value not in choices:
        raise ValueError(f"{name}: choose {' or '.join(choices)}.")
    return value


def _upstream_error(exc: MuseError) -> acp.RequestError:
    if isinstance(exc, MuseAuthError):
        return acp.RequestError.auth_required({"message": str(exc)})
    return acp.RequestError(-32001, str(exc) or "Muse gateway request failed.")


def _diff_snapshot(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_DIFF_FILE_BYTES + 1)
        if len(data) <= MAX_DIFF_FILE_BYTES:
            return data.decode("utf-8")
    except (OSError, UnicodeError):
        pass
    return None


def _text_content(text: str) -> s.ContentToolCallContent:
    return s.ContentToolCallContent(content=s.TextContentBlock(text=text))


class MuseAcpAgent(acp.Agent):
    def __init__(
        self,
        settings: Settings,
        transport: AcpMuseTransport,
        *,
        proxy_manager: ProxyManager | None = None,
        mode: str | None = None,
        approval: str | None = None,
        defer_commands: bool = False,
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.proxy_manager = proxy_manager or ProxyManager(settings)
        self.default_mode = cast(
            SessionMode, _setting(mode or settings.acp_default_mode, choices=MODES, name="ACP mode")
        )
        self.approval_mode = cast(
            ApprovalMode,
            _setting(
                approval or settings.acp_approval_mode, choices=APPROVAL_MODES, name="ACP approval"
            ),
        )
        self.store = AcpSessionStore(settings.data_dir)
        registry = AcpThreadRegistry(settings.data_dir, transport.scope)
        self.pool = WarmThreadPool(
            transport, registry, size=settings.acp_warm_pool_size, session_store=self.store
        )
        self.sessions: dict[str, AcpSessionState] = {}
        self.conn: acp.Client | None = None
        self._defer_commands = defer_commands
        self._setup_requests: dict[int | str | None, str | None] = {}
        self._load_lock = asyncio.Lock()

    def on_connect(self, conn: acp.Client) -> None:
        self.conn = conn

    def observe_rpc(self, event: StreamEvent) -> Awaitable[None] | None:
        """Send command discovery after setup responses, when IDEs know the session ID."""
        message = event.message
        if "id" not in message:
            return None
        request_id = message["id"]
        if event.direction == StreamDirection.INCOMING:
            method = message.get("method")
            if method == acp.AGENT_METHODS["session_new"]:
                self._setup_requests[request_id] = None
            elif method == acp.AGENT_METHODS["session_load"]:
                params = message.get("params") or {}
                if isinstance(params, dict) and isinstance(params.get("sessionId"), str):
                    self._setup_requests[request_id] = params["sessionId"]
            return None
        if request_id in self._setup_requests:
            session_id = self._setup_requests.pop(request_id)
            if isinstance(result := message.get("result"), dict):
                session_id = session_id or result.get("sessionId")
                if isinstance(session_id, str):
                    return self._advertise_commands(session_id)
        return None

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: s.ClientCapabilities | None = None,
        client_info: s.Implementation | None = None,
        **kwargs: Any,
    ) -> s.InitializeResponse:
        self.pool.start()
        return s.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=s.Implementation(
                name="muse-connect", title="MuseConnect ACP", version=__version__
            ),
            agent_capabilities=s.AgentCapabilities(
                load_session=True,
                session_capabilities=s.SessionCapabilities(list=s.SessionListCapabilities()),
                prompt_capabilities=s.PromptCapabilities(embedded_context=True, image=True),
                mcp_capabilities=s.McpCapabilities(http=True, sse=True),
            ),
            auth_methods=[],
        )

    async def _update(self, session_id: str, update: SessionUpdate) -> None:
        if self.conn is not None:
            await self.conn.session_update(session_id=session_id, update=update)

    async def _message(self, state: AcpSessionState, text: str) -> None:
        if text and not state.cancel_event.is_set():
            await self._update(state.id, s.AgentMessageChunk(content=s.TextContentBlock(text=text)))

    async def _advertise_commands(self, session_id: str) -> None:
        await self._update(
            session_id,
            s.AvailableCommandsUpdate(
                available_commands=[
                    s.AvailableCommand(
                        name=name,
                        description=description,
                        input=s.UnstructuredCommandInput(hint=_COMMAND_HINTS[name])
                        if name in _COMMAND_HINTS
                        else None,
                    )
                    for name, description in _COMMANDS.items()
                ]
            ),
        )

    @staticmethod
    def _modes(state: AcpSessionState) -> s.SessionModeState:
        return s.SessionModeState(current_mode_id=state.record.mode, available_modes=list(_MODES))

    def _state(self, session_id: str) -> AcpSessionState:
        if session_id not in self.sessions:
            raise acp.RequestError.resource_not_found(session_id)
        return self.sessions[session_id]

    @staticmethod
    def _require_idle(state: AcpSessionState) -> None:
        if state.operation.locked():
            raise acp.RequestError.invalid_request({"message": "This ACP session is busy."})

    def _save(self, state: AcpSessionState) -> None:
        state.record.updated_at = utc_now()
        if self.settings.acp_persist_sessions:
            self.store.save(state.record)

    def _reload_instructions(self, state: AcpSessionState) -> None:
        if self.settings.acp_project_instructions:
            state.instructions, state.instruction_paths = load_project_instructions(state.cwd)
        state.bootstrapped = False

    async def _build_state(
        self, record: AcpSessionRecord, mcp_servers: list[McpServer] | None
    ) -> AcpSessionState:
        cwd = Path(record.cwd)
        policy = SecurityPolicy(
            cwd,
            approval_mode=record.approval_mode,
            allow_outside_cwd=self.settings.acp_allow_outside_cwd,
        )
        background = BackgroundShellManager()
        mcp = McpHub()
        proxy = None
        fetch_blocked = ""
        try:
            # Use a public target to apply the configured external egress policy,
            # even if the IDE connects to its Docker bridge through loopback.
            proxy = self.proxy_manager.resolve("muse", target_url="https://muse.ai/")
        except (ProxyRequiredError, ProxyValidationError) as exc:
            fetch_blocked = str(exc)
        toolbox = LocalToolbox(cwd, policy, background, proxy=proxy)
        state = AcpSessionState(
            record, policy, background, toolbox, mcp, fetch_blocked=fetch_blocked
        )
        self._reload_instructions(state)
        if mcp_servers:
            configs = [
                item if isinstance(item, dict) else item.model_dump(mode="json", exclude_none=True)
                for item in mcp_servers
            ]
            try:
                await mcp.connect_servers([item for item in configs if item.get("type") != "acp"])
            except BaseException:
                await mcp.close()
                raise
        return state

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[McpServer] | None = None,
        system_prompt: s.SystemPrompt | None = None,
        config_options: list[s.InitialSessionConfigOption1 | s.InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> s.NewSessionResponse:
        root = _workspace(cwd)
        record = AcpSessionRecord(
            session_id=uuid4().hex,
            muse_thread_id="",
            cwd=str(root),
            title=f"ACP · {root.name or root}",
            mode=self.default_mode,
            approval_mode=self.approval_mode,
            transport_scope=self.transport.scope,
        )
        state = await self._build_state(record, mcp_servers)
        try:
            record.muse_thread_id = await self.pool.acquire(record.title)
            self._save(state)
        except BaseException as exc:
            await self._close_state(state)
            if isinstance(exc, MuseError):
                raise _upstream_error(exc) from None
            raise
        self.sessions[state.id] = state
        if not self._defer_commands:
            await self._advertise_commands(state.id)
        return s.NewSessionResponse(session_id=state.id, modes=self._modes(state))

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        archived: str | None = None,
        **kwargs: Any,
    ) -> s.ListSessionsResponse:
        records = (
            []
            if not self.settings.acp_persist_sessions or archived == "only"
            else (self.store.list_sessions(cwd))
        )
        return s.ListSessionsResponse(
            sessions=[
                s.SessionInfo(
                    session_id=record.session_id,
                    cwd=record.cwd,
                    title=record.title,
                    updated_at=record.updated_at.isoformat(),
                )
                for record in records
                if record.transport_scope == self.transport.scope
            ]
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[McpServer] | None = None,
        additional_directories: list[str] | None = None,
        system_prompt: s.SystemPrompt | None = None,
        config_options: list[s.InitialSessionConfigOption1 | s.InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> s.LoadSessionResponse:
        root = _workspace(cwd)
        async with self._load_lock:
            state = self.sessions.get(session_id)
            record = (
                state.record
                if state is not None
                else (self.store.load(session_id) if self.settings.acp_persist_sessions else None)
            )
            if record is None or record.transport_scope != self.transport.scope:
                raise acp.RequestError.resource_not_found(session_id)
            if Path(record.cwd) != root:
                raise acp.RequestError.invalid_params(
                    {"message": "Session belongs to a different workspace."}
                )
            if state is None:
                state = await self._build_state(record, mcp_servers)
                try:
                    threads = await self.transport.list_acp_threads()
                    if any(thread.session_id == record.muse_thread_id for thread in threads):
                        self.pool.retain(record.muse_thread_id)
                    else:
                        await self._rotate(state, handoff=self._fallback(state))
                    self._save(state)
                except BaseException as exc:
                    await self._close_state(state)
                    if isinstance(exc, MuseError):
                        raise _upstream_error(exc) from None
                    raise
                self.sessions[session_id] = state
            self._require_idle(state)
            async with state.operation:
                state.cancel_event.clear()
                if record.history_preview or record.handoff:
                    last_reply = next(
                        (
                            turn.assistant
                            for turn in reversed(record.history_preview)
                            if turn.assistant
                        ),
                        "",
                    )
                    summary = record.handoff or last_reply
                    await self._message(
                        state,
                        f"Resumed {record.title} · {record.turn_count} turns\n\n{summary[:2000]}",
                    )
                if record.plan:
                    await self._emit_plan(state)
                if not self._defer_commands:
                    await self._advertise_commands(session_id)
                return s.LoadSessionResponse(modes=self._modes(state))

    async def _switch_mode(self, state: AcpSessionState, mode_id: str) -> None:
        if mode_id not in MODES:
            raise acp.RequestError.invalid_params({"message": "Unknown ACP session mode."})
        if state.record.mode == mode_id:
            return
        # A thread taught the local tool protocol should not carry it into cloud chat.
        if state.record.char_count:
            await self._rotate(state, handoff=self._fallback(state))
        state.record.mode = cast(SessionMode, mode_id)
        self._save(state)
        await self._update(state.id, s.CurrentModeUpdate(current_mode_id=mode_id))

    async def set_session_mode(
        self, session_id: str, mode_id: str, **kwargs: Any
    ) -> s.SetSessionModeResponse:
        state = self._state(session_id)
        self._require_idle(state)
        async with state.operation:
            try:
                await self._switch_mode(state, mode_id)
            except MuseError as exc:
                raise _upstream_error(exc) from None
        return s.SetSessionModeResponse()

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        state = self.sessions.get(session_id)
        if (
            state is not None
            and state.turn is not None
            and not state.turn.done()
            and not state.cancel_event.is_set()
        ):
            state.cancel_event.set()
            state.turn.cancel()

    async def prompt(
        self, session_id: str, prompt: list[PromptBlock], **kwargs: Any
    ) -> s.PromptResponse:
        state = self._state(session_id)
        self._require_idle(state)
        async with state.operation:
            text = expand_prompt_blocks(prompt, state.cwd, state.policy)
            attachments = extract_prompt_attachments(prompt)
            if not text.strip() and not attachments:
                raise acp.RequestError.invalid_params({"message": "Enter a prompt."})
            state.cancel_event.clear()
            state.turn = asyncio.create_task(
                self._run_turn(state, text, attachments=attachments or None)
            )
            try:
                stop_reason = await state.turn
            except asyncio.CancelledError:
                await state.background.close_all()
                if not state.cancel_event.is_set():
                    raise
                stop_reason = "cancelled"
            except MuseError as exc:
                raise _upstream_error(exc) from None
            finally:
                state.turn = None
                if state.record.history_preview:
                    last = state.record.history_preview[-1]
                    last.assistant = state.policy.redact_secrets(last.assistant)
                self._save(state)
        return s.PromptResponse(stop_reason=stop_reason)

    async def _run_turn(
        self,
        state: AcpSessionState,
        text: str,
        *,
        attachments: list[Attachment] | None = None,
    ) -> s.StopReason:
        fields = text.strip().split(maxsplit=1)
        command = fields[0].removeprefix("/") if fields else ""
        if fields and fields[0].startswith("/") and command in _COMMANDS:
            await self._slash(state, command, fields[1].strip() if len(fields) == 2 else "")
            return "end_turn"

        state.record.turn_count += 1
        history = HistoryTurn(user=state.policy.redact_secrets(text)[:HISTORY_ENTRY_CHARS])
        state.record.history_preview = [*state.record.history_preview, history][-HISTORY_TURNS:]

        async def emit(delta: str) -> None:
            await self._message(state, delta)
            if len(history.assistant) < HISTORY_ENTRY_CHARS:
                history.assistant += delta[: HISTORY_ENTRY_CHARS - len(history.assistant)]

        if state.record.mode == "cloud_muse":
            if state.record.handoff_pending:
                await self._seed_handoff(state)
                if state.record.handoff_pending:
                    raise MuseGatewayError(
                        "Muse did not accept the saved handoff. Retry the prompt."
                    )
            reply = await self._send(
                state, build_cloud_muse_prompt(text), attachments=attachments, on_delta=emit
            )
            if reply.timed_out:
                await self._message(state, "\nMuse did not finish this reply before the timeout.")
            return "end_turn"

        if not state.bootstrapped:
            text = (
                build_local_coding_prompt(
                    state.instructions,
                    state.mcp.list_tools(),
                    handoff=state.record.handoff if state.record.handoff_pending else "",
                )
                + USER_REQUEST_SEPARATOR
                + text
            )

        reason = await self._tool_loop(state, text, emit, attachments=attachments)
        history.assistant = state.policy.redact_secrets(history.assistant)
        if should_compact(state.record.char_count, self.settings.acp_compact_threshold_chars):
            try:
                await self._compact(state)
            except MuseError:
                await self._message(
                    state,
                    "\nContext compaction could not start a new Muse thread. Use /compact to retry.",
                )
        return reason

    async def _send(
        self,
        state: AcpSessionState,
        text: str,
        *,
        attachments: list[Attachment] | None = None,
        on_delta: DeltaCallback | None = None,
        mode: str | None = None,
    ) -> MuseReply:
        if state.cancel_event.is_set():
            raise asyncio.CancelledError
        thread_id = state.record.muse_thread_id
        self.pool.registry.touch(thread_id)
        state.record.char_count += len(text)
        emitted = False

        async def relay(delta: str) -> None:
            nonlocal emitted
            if state.cancel_event.is_set():
                raise asyncio.CancelledError
            if delta and on_delta is not None:
                emitted = True
                await on_delta(delta)

        send_kwargs: dict[str, Any] = {
            "mode": mode or state.record.mode,
            "on_delta": relay if on_delta is not None else None,
        }
        if attachments:
            send_kwargs["attachments"] = attachments
        reply = await self.transport.send_prompt(thread_id, text, **send_kwargs)
        state.record.char_count += len(reply.text)
        if not emitted and reply.text and on_delta is not None:
            await relay(reply.text)
        return reply

    async def _tool_loop(
        self,
        state: AcpSessionState,
        text: str,
        emit: DeltaCallback,
        *,
        attachments: list[Attachment] | None = None,
    ) -> s.StopReason:
        async def reply_and_calls(
            text: str, turn_attachments: list[Attachment] | None = None
        ) -> tuple[MuseReply, list[ParsedToolCall], str]:
            parser = StreamingToolParser()
            calls: list[ParsedToolCall] = []
            visible: list[str] = []

            async def consume(chunk: ParseChunk) -> None:
                calls.extend(chunk.tool_calls)
                if chunk.visible_text:
                    visible.append(chunk.visible_text)
                    await emit(chunk.visible_text)

            async def feed(delta: str) -> None:
                await consume(parser.feed(delta))

            reply = await self._send(
                state, text, attachments=turn_attachments, on_delta=feed
            )
            await consume(parser.flush())
            return reply, calls, "".join(visible).strip()

        probed = False
        pending_attachments = attachments
        for _ in range(MAX_TOOL_ROUNDS):
            reply, calls, message = await reply_and_calls(text, pending_attachments)
            pending_attachments = None
            if reply.timed_out:
                await self._message(state, "\nMuse did not finish this reply before the timeout.")
                return "end_turn"
            state.bootstrapped = True
            state.record.handoff_pending = False

            if not calls:
                incomplete = any(step["status"] != "completed" for step in state.record.plan)
                if incomplete and not probed and len(message) < 100 and message.upper() != "DONE":
                    probed = True
                    text = CONTINUE_PLAN_PROMPT
                    continue
                return "end_turn"
            outputs: list[str] = []
            for call in calls[:MAX_CALLS_PER_ROUND]:
                if state.cancel_event.is_set():
                    raise asyncio.CancelledError
                result, done = await self._handle_tool(state, call)
                if done:
                    await emit(result.output)
                    return "end_turn"
                outputs.append(
                    state.policy.redact_secrets(format_tool_result_message(call.name, result))
                )
            if len(calls) > MAX_CALLS_PER_ROUND:
                outputs.append(
                    "[ERROR] Tool batch limit reached. Reissue any still-needed calls next."
                )
            results = "\n\n".join(outputs)
            if len(results) > MAX_TOOL_BATCH_CHARS:
                results = results[:MAX_TOOL_BATCH_CHARS] + "\n[Tool batch output truncated.]"
            text = "Tool results:\n" + results
        await self._message(
            state, "\nThis turn reached the tool round limit. Send a prompt to continue."
        )
        return "max_turn_requests"

    async def _emit_plan(self, state: AcpSessionState) -> None:
        await self._update(
            state.id,
            s.AgentPlanUpdate(
                entries=[s.PlanEntry.model_validate(entry) for entry in state.record.plan],
            ),
        )

    async def _handle_tool(
        self, state: AcpSessionState, call: ParsedToolCall
    ) -> tuple[ToolExecutionResult, bool]:
        name, args = call.name, call.arguments
        if "_parse_error" in args:
            return ToolExecutionResult(False, "Tool arguments must be a valid JSON object."), False
        if name == "update_plan":
            steps = args.get("steps")
            if not isinstance(steps, list):
                return ToolExecutionResult(
                    False, "Provide steps with content and a valid status."
                ), False
            try:
                plan = _PlanChange.model_validate(
                    {
                        "steps": [
                            {"priority": "medium", **step} if isinstance(step, dict) else step
                            for step in steps[:MAX_PLAN_ENTRIES]
                        ],
                    }
                )
            except ValidationError:
                return ToolExecutionResult(
                    False, "Provide steps with content and a valid status."
                ), False
            state.record.plan = [
                entry.model_copy(
                    update={"content": state.policy.redact_secrets(entry.content)[:1_000]}
                ).model_dump(mode="json", exclude_none=True)
                for entry in plan.steps
            ]
            await self._emit_plan(state)
            return ToolExecutionResult(True, "Plan updated."), False
        if name == "task_done":
            try:
                done = _TaskDone.model_validate(args)
            except ValidationError:
                return ToolExecutionResult(
                    False, "Provide a summary and a list of modified files."
                ), False
            summary = state.policy.redact_secrets(done.summary).strip() or "Task complete."
            if state.toolbox.modified_files:
                files = ", ".join(state.toolbox.modified_files)
                summary += "\n\nFiles changed: " + state.policy.redact_secrets(files)
            return ToolExecutionResult(True, summary), True
        return await self._execute_tool(state, call), False

    @staticmethod
    def _permissions_key(call: ParsedToolCall, path: Path | None) -> tuple[str, str]:
        if path is not None:
            return call.name, os.path.normcase(str(path))
        if call.name.startswith("mcp__"):
            return call.name, ""
        return call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)

    async def _ask_permission(
        self,
        state: AcpSessionState,
        tool_call: s.ToolCallUpdate,
        key: tuple[str, str],
        *,
        must_ask: bool,
    ) -> bool:
        remembered = state.approvals.get(key)
        if remembered is not None and (not must_ask or not remembered):
            return remembered
        if self.conn is None or not callable(
            request := getattr(self.conn, "request_permission", None)
        ):
            return False
        options = [
            s.PermissionOption(
                option_id=option, name=option.replace("_", " ").capitalize(), kind=option
            )
            for option in _PERMISSIONS
            if not (must_ask and option == "allow_always")
        ]
        try:
            response = await request(session_id=state.id, tool_call=tool_call, options=options)
        except (acp.RequestError, ConnectionError, NotImplementedError):
            return False
        if response is None or not isinstance(response.outcome, s.AllowedOutcome):
            return False
        option = response.outcome.option_id
        if option not in {item.option_id for item in options}:
            return False
        allowed = option in {"allow_once", "allow_always"}
        if option.endswith("_always") and (not must_ask or not allowed):
            state.approvals[key] = allowed
        return allowed

    async def _execute_tool(
        self, state: AcpSessionState, call: ParsedToolCall
    ) -> ToolExecutionResult:
        name, args = call.name, call.arguments
        is_mcp = name.startswith("mcp__")
        path = None
        argument_path = args.get("path")
        kind = _TOOL_KINDS.get(name, "other")
        call_id = uuid4().hex
        title = name
        result = None
        decision = "deny"
        try:
            if isinstance(argument_path, str) and not is_mcp:
                path = state.policy.resolve_path(argument_path)
                title = f"{name} · {path.name}"
            elif name == "run_shell" and isinstance(args.get("command"), str):
                title = state.policy.redact_secrets(args["command"])[:200]
            if name == "web_fetch":
                if state.fetch_blocked:
                    result = ToolExecutionResult(False, state.fetch_blocked)
                else:
                    decision = await asyncio.to_thread(state.policy.decide_tool_action, name, args)
            else:
                decision = state.policy.decide_tool_action(
                    name,
                    args,
                    mcp_read_only=is_mcp and state.mcp.is_read_only(name),
                )
        except (SandboxError, ValueError) as exc:
            result = ToolExecutionResult(False, state.policy.redact_secrets(str(exc)))

        locations = [s.ToolCallLocation(path=str(path))] if path is not None else None
        raw_input = state.policy.redact_secrets(json.dumps(args, ensure_ascii=False))[:8_000]
        await self._update(
            state.id,
            s.ToolCallStart(
                tool_call_id=call_id,
                name=name,
                title=title,
                kind=kind,
                status="in_progress",
                raw_input=raw_input,
                locations=locations,
            ),
        )
        before = None
        before_exists = False
        try:
            if result is None and decision == "deny":
                result = ToolExecutionResult(
                    False, f"Denied by the {state.record.approval_mode} policy."
                )
            if result is None and decision == "ask":
                preview = state.toolbox.preview_diff(name, args) if name in _WRITE_TOOLS else None
                preview_content = (
                    [_text_content("```diff\n" + state.policy.redact_secrets(preview) + "\n```")]
                    if preview
                    else None
                )
                key = self._permissions_key(call, path)
                must_ask = name == "run_shell" and state.policy.is_global_package_install(
                    str(args.get("command", ""))
                )
                if not await self._ask_permission(
                    state,
                    s.ToolCallUpdate(
                        tool_call_id=call_id,
                        name=name,
                        title=title,
                        kind=kind,
                        status="in_progress",
                        content=preview_content,
                        raw_input=raw_input,
                        locations=locations,
                    ),
                    key,
                    must_ask=must_ask,
                ):
                    result = ToolExecutionResult(
                        False, "The editor did not approve this tool call."
                    )
                elif name in _WRITE_TOOLS and state.toolbox.preview_diff(name, args) != preview:
                    result = ToolExecutionResult(
                        False, "The file changed during approval. Read it and retry."
                    )
            if result is None:
                if state.cancel_event.is_set():
                    raise asyncio.CancelledError
                if name in _WRITE_TOOLS:
                    before_exists = path is not None and path.is_file()
                    before = _diff_snapshot(path)
                result = (
                    await state.mcp.call_tool(name, args)
                    if is_mcp
                    else await state.toolbox.execute(name, args)
                )
        except asyncio.CancelledError:
            with suppress(ConnectionError, acp.RequestError):
                await self._update(
                    state.id,
                    s.ToolCallProgress(
                        tool_call_id=call_id,
                        status="failed",
                        content=[_text_content("Cancelled.")],
                    ),
                )
            raise
        except (OSError, ValueError) as exc:
            result = ToolExecutionResult(False, state.policy.redact_secrets(str(exc)))
        content: list[ToolContent] = (
            [_text_content(state.policy.redact_secrets(result.output)[:12_000])]
            if result.output
            else []
        )
        if result.diff:
            after = _diff_snapshot(path)
            if path is not None and after is not None and (before is not None or not before_exists):
                content.append(
                    s.FileEditToolCallContent(
                        path=str(path),
                        old_text=state.policy.redact_secrets(before)
                        if before is not None
                        else None,
                        new_text=state.policy.redact_secrets(after),
                    )
                )
            else:
                diff = state.policy.redact_secrets(result.diff)
                content.append(_text_content(f"```diff\n{diff}\n```"))
        await self._update(
            state.id,
            s.ToolCallProgress(
                tool_call_id=call_id,
                status="completed" if result.ok else "failed",
                content=content,
                raw_output=state.policy.redact_secrets(
                    json.dumps(result.metadata, ensure_ascii=False, default=str)
                )
                if result.metadata
                else None,
            ),
        )
        return result

    def _fallback(self, state: AcpSessionState) -> str:
        return build_fallback_handoff(
            state.record.history_preview,
            plan=state.record.plan,
            modified_files=state.toolbox.modified_files,
            previous_handoff=state.record.handoff,
        )

    async def _rotate(self, state: AcpSessionState, *, handoff: str = "") -> None:
        old_id = state.record.muse_thread_id
        state.record.muse_thread_id = await self.pool.acquire(state.record.title)
        self.pool.release(old_id)
        state.record.char_count = 0
        state.record.handoff = handoff
        state.record.handoff_pending = bool(handoff)
        state.bootstrapped = False

    async def _seed_handoff(self, state: AcpSessionState) -> None:
        text = build_cloud_muse_prompt(
            "Keep this handoff for the next user request. Acknowledge it without taking any action.",
            handoff=state.record.handoff,
        )
        try:
            reply = await self._send(state, text, mode="cloud_muse")
            state.record.handoff_pending = reply.timed_out
        except MuseError as exc:
            log.warning("ACP handoff is pending after a gateway error (%s)", type(exc).__name__)

    async def _compact(self, state: AcpSessionState) -> None:
        context = self._fallback(state)
        try:
            reply = await self._send(state, build_compaction_prompt(context))
        except MuseError:
            reply = None
        summary = reply.text.strip() if reply is not None and not reply.timed_out else ""
        handoff = state.policy.redact_secrets(summary or context)[:HANDOFF_CHARS]
        await self._rotate(state, handoff=handoff)
        await self._seed_handoff(state)

    async def _slash(self, state: AcpSessionState, command: str, arg: str) -> None:
        record = state.record
        match command:
            case "status":
                servers = state.mcp.status_summary()
                text = (
                    f"MuseConnect ACP {__version__}\nMode: {record.mode}\nApproval: {record.approval_mode}\n"
                    f"Workspace: {state.cwd}\nTurns: {record.turn_count}\n"
                    f"Context: {record.char_count:,} / {self.settings.acp_compact_threshold_chars:,} chars\n"
                    f"Project instructions: {len(state.instruction_paths)} files · MCP: {len(servers)} servers"
                )
            case "mode":
                if arg and arg not in MODES:
                    text = "Usage: /mode local_coding | cloud_muse"
                else:
                    if arg:
                        await self._switch_mode(state, arg)
                    text = f"Mode: {record.mode}"
            case "compact":
                await self._compact(state)
                text = "Context compacted into a fresh Muse thread."
            case "clear":
                await self._rotate(state)
                await state.background.close_all()
                state.approvals.clear()
                state.toolbox.read_files.clear()
                state.toolbox.modified_files.clear()
                record.history_preview.clear()
                record.plan.clear()
                record.turn_count = 0
                await self._emit_plan(state)
                text = "Started a fresh Muse thread."
            case "memory":
                if arg == "reload":
                    self._reload_instructions(state)
                text = "\n".join(state.instruction_paths) or "No project instruction files loaded."
            case "sessions":
                saved = (await self.list_sessions(cwd=record.cwd)).sessions
                text = (
                    "\n".join(f"{item.session_id} · {item.title}" for item in saved)
                    or "No saved sessions."
                )
            case "shells":
                shells = state.background.list_shells()
                text = (
                    state.policy.redact_secrets(json.dumps(shells, ensure_ascii=False, indent=2))
                    if shells
                    else "No background shells."
                )
            case "clear-pool":
                removed = await self.pool.clear()
                text = f"Removed {removed} idle warm threads."
            case _:
                text = "\n".join(
                    f"/{name} — {description}" for name, description in _COMMANDS.items()
                )
                text += "\n\nLocal tools: " + ", ".join(LOCAL_TOOLS)
        await self._message(state, text)

    async def _close_state(self, state: AcpSessionState) -> None:
        self.pool.release(state.record.muse_thread_id)
        try:
            await state.background.close_all()
        finally:
            await state.mcp.close()

    async def close(self) -> None:
        async def finish(state: AcpSessionState) -> None:
            await self.cancel(state.id)
            try:
                if state.turn is not None:
                    await asyncio.gather(state.turn, return_exceptions=True)
            finally:
                await self._close_state(state)

        try:
            failures = await asyncio.gather(
                *(finish(state) for state in self.sessions.values()),
                return_exceptions=True,
            )
            for failure in failures:
                if isinstance(failure, BaseException):
                    log.warning("ACP session shutdown failed (%s)", type(failure).__name__)
        finally:
            self.sessions.clear()
            await self.pool.close()


async def _build_transport(
    settings: Settings, *, remote_url: str | None, remote_token: str | None, mock: bool
) -> tuple[AcpMuseTransport, ProxyManager]:
    manager = await load_acp_proxy_policy(settings)
    url = remote_url if remote_url is not None else settings.acp_remote_url
    token = remote_token if remote_token is not None else settings.acp_remote_token
    if url.strip():
        url = url.strip()
        return RemoteBridgeAcpTransport(
            url,
            token,
            proxy=manager.resolve("muse", target_url=url),
        ), manager
    return LocalMuseAcpTransport(settings, mock=mock, proxy_manager=manager), manager


async def run_acp_stdio(
    settings: Settings,
    *,
    remote_url: str | None = None,
    remote_token: str | None = None,
    mock: bool = False,
    mode: str | None = None,
    approval: str | None = None,
) -> int:
    logging.basicConfig(
        level=settings.muse_connect_log_level.upper(),
        stream=sys.stderr,
        force=True,
    )
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if not settings.acp_enabled:
        log.error("ACP is disabled (ACP_ENABLED=false).")
        return 1
    try:
        transport, manager = await _build_transport(
            settings,
            remote_url=remote_url,
            remote_token=remote_token,
            mock=mock,
        )
        agent = MuseAcpAgent(
            settings,
            transport,
            proxy_manager=manager,
            mode=mode,
            approval=approval,
            defer_commands=True,
        )
        try:
            await transport.connect()
            await acp.run_agent(agent, observers=[agent.observe_rpc])
        finally:
            try:
                await agent.close()
            finally:
                await transport.close()
    except (MuseError, ProxyRequiredError, ProxyValidationError, ValueError) as exc:
        log.error("ACP startup failed: %s", exc)
        return 1
    except (OSError, SQLiteError) as exc:
        log.error(
            "ACP runtime failed (%s). Check the data directory and stdio pipes.", type(exc).__name__
        )
        return 1
    return 0


async def cleanup_acp_threads(settings: Settings, *, dry_run: bool, all_threads: bool) -> int:
    transport, _ = await _build_transport(settings, remote_url=None, remote_token=None, mock=False)
    pool = WarmThreadPool(
        transport,
        AcpThreadRegistry(settings.data_dir, transport.scope),
        size=0,
        session_store=AcpSessionStore(settings.data_dir),
    )
    if dry_run:
        return await pool.cleanup_threads(all_threads=all_threads, dry_run=True)
    try:
        await transport.connect()
        return await pool.cleanup_threads(all_threads=all_threads)
    finally:
        await transport.close()


def _client_launch(
    remote_url: str | None,
    token_placeholder: str,
    mock: bool,
    mode: str,
    approval: str,
) -> tuple[list[str], dict[str, str]]:
    args = [
        "acp",
        "--mode",
        _setting(mode, choices=MODES, name="ACP mode"),
        "--approval",
        _setting(approval, choices=APPROVAL_MODES, name="ACP approval"),
    ]
    env = {"MUSE_CONNECT_DATA_DIR": str(Settings().data_dir), "ACP_REMOTE_URL": ""}
    if mock:
        args.append("--mock")
    if remote_url:
        args.extend(["--remote", remote_url])
        env["ACP_REMOTE_TOKEN"] = token_placeholder
    return args, env


def build_codeg_config(
    *,
    remote_url: str | None = None,
    token_placeholder: str = "<YOUR_ADMIN_TOKEN>",
    mock: bool = False,
    mode: str = "local_coding",
    approval: str = "ask",
) -> dict[str, Any]:
    args, env = _client_launch(remote_url, token_placeholder, mock, mode, approval)
    return {
        "id": "muse-connect",
        "name": "MuseConnect ACP",
        "version": __version__,
        "distribution": {
            "uvx": {
                "package": str(Path(__file__).resolve().parents[3]),
                "cmd": "muse-connect",
                "args": args,
                "env": env,
            }
        },
    }


def build_zed_config(
    *,
    remote_url: str | None = None,
    token_placeholder: str = "<YOUR_ADMIN_TOKEN>",
    mock: bool = False,
    mode: str = "local_coding",
    approval: str = "ask",
) -> dict[str, Any]:
    args, env = _client_launch(remote_url, token_placeholder, mock, mode, approval)
    return {
        "agent_servers": {
            "muse-connect": {
                "type": "custom",
                "command": shutil.which("muse-connect") or "muse-connect",
                "args": args,
                "env": env,
            }
        }
    }
