"""Run one compatibility turn, including state commit after client disconnects."""

from __future__ import annotations

import asyncio
import logging
import math
import random
from asyncio import sleep
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

import httpx
from fastapi import FastAPI

from muse_connect.acp.transport import create_muse_thread
from muse_connect.compat.audit import RequestAudit, redacted_log
from muse_connect.compat.files import CompatFiles
from muse_connect.compat.prompt import (
    TOOL_NUDGE,
    ToolPolicy,
    Transcript,
    assistant_history,
    looks_like_plan,
    parse_reply,
)
from muse_connect.compat.resilience import gateway_error, thread_rejected
from muse_connect.compat.schema import (
    CompatError,
    CompatRequest,
    CompatResult,
    Protocol,
    messages_hash,
)
from muse_connect.compat.sessions import (
    CLEANUP_INTERVAL,
    CompatSessions,
    SessionRecord,
    conversation_key,
    expiry,
)
from muse_connect.compat.tool_validation import InvalidToolReply
from muse_connect.config import ApiMode
from muse_connect.models import Attachment, MuseReply, utc_now
from muse_connect.muse.base import MuseError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError

if TYPE_CHECKING:
    from muse_connect.config import Settings
    from muse_connect.core.router import MessageRouter
    from muse_connect.muse.base import MuseClient
    from muse_connect.store import StateStore


_T = TypeVar("_T")
_Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]
_LOG = logging.getLogger(__name__)
_UPSTREAM = (
    MuseError,
    ProxyRequiredError,
    ProxyValidationError,
    OSError,
    httpx.HTTPError,
    httpx.InvalidURL,
)


@dataclass(frozen=True, slots=True)
class TurnTarget:
    key: str
    legacy_key: str
    owner: str
    conversation_id: str
    explicit: bool
    expose_id: bool
    mode: ApiMode
    mode_requested: bool
    system_hash: str
    client: str
    display_model: str
    pin: str


@dataclass(frozen=True, slots=True)
class TurnReady:
    target: TurnTarget
    mode: ApiMode
    session_id: str | None
    input_tokens: int
    rebuilt: bool = False
    context_lost: bool = False

    @property
    def conversation_id(self) -> str | None:
        return self.target.conversation_id if self.target.expose_id else None

    @property
    def headers(self) -> dict[str, str]:
        headers = {
            "X-Muse-Session-Id": self.session_id or "",
            "X-Muse-Conversation": self.conversation_id or self.target.key,
            "X-Muse-Mode": self.mode,
        }
        if self.rebuilt:
            headers["X-Muse-Rebuilt"] = "1"
        if self.context_lost:
            headers["X-Muse-Context-Lost"] = "1"
        return headers


def mode_conflict() -> CompatError:
    return CompatError(
        "此会话已绑定对话模式，请沿用原模式或使用新的会话 ID。", code="conversation_mode_conflict"
    )


def conversation_missing() -> CompatError:
    return CompatError("找不到此会话。", 404, "conversation_not_found")


class CompatEngine:
    def __init__(
        self, settings: Settings, store: StateStore, muse: MuseClient, router: MessageRouter
    ) -> None:
        self.settings = settings
        self.store = store
        self.muse = muse
        self.router = router
        self.capacity = self
        self.sessions = CompatSessions(store, muse)
        file_dir = settings.data_dir / "compat_files"
        # The demo runtime uses an in-memory index; never sweep persisted user blobs with it.
        self.files = CompatFiles(
            store, file_dir / "mock" if store.db_path == Path(":memory:") else file_dir
        )
        self.requests_total = self.active_requests = self.errors_total = 0
        self.rate_limited_total = self.retried_total = 0
        self._in_flight = 0
        self._rate_hits: dict[str, deque[float]] = {}
        self._next_rate_sweep = 0.0
        self._jobs: set[asyncio.Task[Any]] = set()
        self._auto_cleanup: asyncio.Task[None] | None = None
        self._next_cleanup = 0.0
        self._closing = False

    def lifespan(self, inner: _Lifespan | None) -> _Lifespan:
        @asynccontextmanager
        async def run(app: FastAPI) -> AsyncIterator[None]:
            async with inner(app) if inner is not None else nullcontext():
                self._closing = False
                if self.files.directory.is_dir():
                    await self._cleanup(0)
                try:
                    yield
                finally:
                    # Detached turns must commit before the runtime closes Muse/SQLite.
                    await self.close()

        return run

    async def close(self) -> None:
        self._closing = True
        if self._jobs:
            await asyncio.gather(*self._jobs, return_exceptions=True)

    def _spawn(self, coroutine: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
        task = asyncio.create_task(coroutine)
        self._jobs.add(task)

        def release(done: asyncio.Task[_T]) -> None:
            self._jobs.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(release)
        return task

    def begin(self, protocol: Protocol) -> RequestAudit:
        self.requests_total += 1
        self.active_requests += 1
        return RequestAudit(protocol, self.settings.api_default_mode)

    def admit(self, owner: str) -> None:
        limit = self.settings.api_rate_limit_per_min
        if not limit:
            self._rate_hits.clear()
            return
        now = monotonic()
        cutoff = now - 60
        if now >= self._next_rate_sweep:
            self._rate_hits = {
                key: hits for key, hits in self._rate_hits.items() if hits[-1] > cutoff
            }
            self._next_rate_sweep = now + 60
        hits = self._rate_hits.setdefault(owner, deque())
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= limit:
            self.rate_limited_total += 1
            # A live config change can reduce the limit below the current window size.
            wait = hits[len(hits) - limit] - cutoff
            raise CompatError(
                "请求频率超过当前 API 密钥的上限，请稍后重试。",
                429,
                "rate_limit_exceeded",
                retry_after=max(1, math.ceil(wait)),
            )
        hits.append(now)

    @asynccontextmanager
    async def _turn_slot(self) -> AsyncIterator[None]:
        if self._in_flight >= self.settings.api_max_concurrency:
            self.rate_limited_total += 1
            raise CompatError("API 并发已满，请稍后重试。", 429, "server_busy", retry_after=1)
        self._in_flight += 1
        try:
            yield
        finally:
            self._in_flight -= 1

    async def finish(self, audit: RequestAudit, failed: bool) -> None:
        self.active_requests -= 1
        self.errors_total += int(failed)
        try:
            await self.store.record_activity(
                level="error" if failed else "success",
                kind="api",
                title=f"API · {audit.protocol} · {audit.mode}",
                channel="web",
                metadata=audit.redacted_metadata(),
            )
        except Exception:
            redacted_log(_LOG, logging.WARNING, "兼容 API 活动记录写入失败。", audit.protocol)
        if audit.authorized:
            self._maybe_cleanup()

    def _maybe_cleanup(self) -> None:
        now = monotonic()
        if self._closing or now < self._next_cleanup:
            return
        if self._auto_cleanup is not None and not self._auto_cleanup.done():
            return
        self._next_cleanup = now + CLEANUP_INTERVAL.total_seconds()
        self._auto_cleanup = self._spawn(self._cleanup(self.settings.api_side_idle_hours))

    async def _cleanup(self, hours: int) -> None:
        try:
            await self.files.cleanup()
        except Exception:
            redacted_log(_LOG, logging.WARNING, "兼容 API 文件清理未完成。")
        if hours:
            try:
                await self.sessions.cleanup(hours, auto=True)
            except Exception:
                redacted_log(_LOG, logging.WARNING, "兼容 API 会话自动清理未完成。")

    async def _before_send(
        self, work: Callable[[], Coroutine[Any, Any, _T]], protocol: Protocol
    ) -> _T:
        retries = self.settings.api_retry_max
        for attempt in range(retries + 1):
            try:
                return await work()
            except (*_UPSTREAM, ValueError) as exc:
                error = gateway_error(exc)
                if (
                    attempt == retries
                    or error.action != "retry"
                    or error.status not in {502, 503, 504}
                ):
                    raise error from None
            delay = 0.5 * (2**attempt)
            await sleep(min(8.0, delay + random.uniform(0.0, delay / 2)))
            self.retried_total += 1
            redacted_log(_LOG, logging.INFO, "发送前的 Muse 操作正在重试。", protocol)
        raise AssertionError("retry loop has no result")

    async def _create_side(self, title: str, protocol: Protocol) -> str:
        thread = await self._before_send(lambda: create_muse_thread(self.muse, title), protocol)
        return thread.session_id

    async def _remove_temporary(self, entry: str, draft: SessionRecord) -> None:
        try:
            await self.sessions.remove_locked(entry, draft)
        except Exception:
            redacted_log(_LOG, logging.WARNING, "API 临时旁支回收未完成。", draft.protocol)

    def _record(
        self,
        key: str,
        logical_id: str,
        owner: str,
        sid: str | None,
        mode: ApiMode,
        title: str,
        client: str,
        model: str,
        protocol: Protocol,
        owned: bool,
        previous: SessionRecord | None = None,
        *,
        rebuilt: bool = False,
    ) -> SessionRecord:
        now = utc_now()
        return SessionRecord(
            conversation_key=key,
            conversation_id=logical_id,
            owner=owner,
            session_id=sid,
            mode=mode,
            title=title,
            client=client,
            model=model,
            protocol=protocol,
            turns=previous.turns if previous is not None else 0,
            created_at=previous.created_at if previous is not None else now,
            last_used_at=now,
            expires_at=expiry(now, self.settings.api_side_idle_hours),
            rebuilds=(previous.rebuilds if previous is not None else 0) + int(rebuilt),
            owned=owned,
        )

    async def create_conversation(
        self,
        owner: str,
        logical_id: str,
        mode: ApiMode | None,
        title: str,
    ) -> SessionRecord:
        key = conversation_key(owner, logical_id)
        async with self.sessions.locked(key, self.settings.api_lock_timeout_sec):
            previous = await self.sessions.get(key)
            if previous is not None:
                if not previous.expired(utc_now(), self.settings.api_side_idle_hours):
                    if mode is not None and previous.mode != mode:
                        raise mode_conflict()
                    return previous
                await self.sessions.remove_locked(key, previous)
            mode = mode or ("main" if self.settings.api_default_mode == "main" else "side")
            title = title or ("Main Chat" if mode == "main" else f"[API] {key[:6]}")
            sid = await self._create_side(title, "openai") if mode == "side" else None
            record = self._record(
                key, logical_id, owner, sid, mode, title, "API", "muse", "openai", bool(sid)
            )
            try:
                await self.sessions.save(key, record)
            except Exception:
                await self._remove_temporary(key, record)
                raise
            return record

    async def get_conversation(self, owner: str, logical_id: str) -> SessionRecord:
        record = await self.sessions.get(conversation_key(owner, logical_id))
        if (
            record is None
            or record.owner != owner
            or record.expired(utc_now(), self.settings.api_side_idle_hours)
        ):
            raise conversation_missing()
        return record

    async def delete_conversation(self, owner: str, logical_id: str) -> None:
        key = conversation_key(owner, logical_id)
        async with self.sessions.locked(key, self.settings.api_lock_timeout_sec):
            await self.sessions.remove_locked(key, await self.get_conversation(owner, logical_id))

    def start(
        self, policy: ToolPolicy, target: TurnTarget, audit: RequestAudit
    ) -> tuple[asyncio.Future[TurnReady | None], asyncio.Task[CompatResult]]:
        ready: asyncio.Future[TurnReady | None] = asyncio.get_running_loop().create_future()
        task = self._spawn(
            self._run(
                policy,
                target,
                audit,
                ready,
                self.settings.api_max_prompt_chars,
                self.settings.api_lock_timeout_sec,
                self.settings.api_tool_repair_retries,
            )
        )
        return ready, task

    async def _run(
        self,
        policy: ToolPolicy,
        target: TurnTarget,
        audit: RequestAudit,
        ready: asyncio.Future[TurnReady | None],
        limit: int,
        lock_timeout: int,
        repairs: int,
    ) -> CompatResult:
        failed = True
        entry = target.key if target.mode != "ephemeral" else f"ephemeral:{uuid4().hex}"
        try:
            async with self.sessions.locked(entry, lock_timeout), self.capacity._turn_slot():
                result = await self._send(
                    policy, target, audit, ready, entry, limit, lock_timeout, repairs
                )
            failed = False
            return result
        except CompatError:
            raise
        except _UPSTREAM as exc:
            raise gateway_error(exc) from None
        except Exception:
            redacted_log(_LOG, logging.ERROR, "兼容 API 请求处理失败。", audit.protocol)
            raise CompatError("兼容 API 处理失败，请检查服务状态。", 500) from None
        finally:
            if not ready.done():
                ready.set_result(None)
            await self.finish(audit, failed)

    async def _reply(
        self, text: str, sid: str | None, attachments: list[Attachment] | None = None
    ) -> MuseReply:
        reply = await self.router.send_from_web(
            text, session_id=sid, attachments=attachments or None
        )
        if reply.timed_out and not (reply.text.strip() or reply.attachments or reply.choices):
            raise TimeoutError
        return reply

    async def _validated_result(
        self,
        reply: MuseReply,
        sid: str | None,
        policy: ToolPolicy,
        input_tokens: int,
        repairs: int,
        limit: int,
    ) -> CompatResult:
        attempts = repairs
        expects_action = policy.action_expected
        nudges = 1 if self.settings.api_tool_nudge and expects_action else 0
        repaired = False
        nudged = False
        while True:
            try:
                result = parse_reply(reply.text, policy, input_tokens)
                if result.calls:
                    return result
                if repaired:
                    raise InvalidToolReply(["上轮未返回修正后的工具调用。"])
                if nudges and (policy.requires_call or looks_like_plan(result.text)):
                    nudges -= 1
                    _LOG.info(
                        "Muse 未返回工具调用，追问一次（tool_choice=%s）",
                        policy.request.tool_choice.mode,
                    )
                    reply = await self._reply(TOOL_NUDGE[:limit], sid)
                    nudged = True
                    continue
                if policy.requires_call and expects_action:
                    raise CompatError(
                        "Muse 未按要求调用工具，请重试或改用 tool_choice=auto。",
                        502,
                        "tool_call_required",
                    )
                if nudged:
                    if looks_like_plan(result.text):
                        _LOG.warning(
                            "Muse 追问后仍只回复计划、未调用工具（tool_choice=%s）",
                            policy.request.tool_choice.mode,
                        )
                        raise CompatError(
                            "Muse 只回复了计划而没有调用工具；请重试，或改用会催促模型的客户端。",
                            502,
                            "tool_call_required",
                        )
                    _LOG.info(
                        "Muse 追问后按文本回复返回（tool_choice=%s）",
                        policy.request.tool_choice.mode,
                    )
                return result
            except InvalidToolReply as exc:
                if not attempts:
                    raise CompatError(
                        "Muse 未返回可用的工具调用，请重试。",
                        502,
                        "invalid_tool_arguments",
                    ) from None
                attempts -= 1
                repaired = True
                reply = await self._reply(exc.repair_prompt()[:limit], sid)

    async def _send(
        self,
        policy: ToolPolicy,
        target: TurnTarget,
        audit: RequestAudit,
        ready: asyncio.Future[TurnReady | None],
        entry: str,
        limit: int,
        lock_timeout: int,
        repairs: int,
    ) -> CompatResult:
        request, pin, mode = policy.request, target.pin, target.mode
        previous = None if mode == "ephemeral" else await self.sessions.get(entry)
        if previous is None and mode != "ephemeral" and target.legacy_key:
            previous = await self.sessions.claim_legacy(
                entry, target.legacy_key, target.owner, target.conversation_id, lock_timeout
            )
        replaced_sid = None
        if previous is not None and previous.expired(utc_now(), self.settings.api_side_idle_hours):
            await self.sessions.remove_locked(entry, previous)
            replaced_sid = previous.session_id
            previous = None
        if target.explicit and previous is not None:
            if target.mode_requested and mode != previous.mode:
                raise mode_conflict()
            mode = previous.mode
            if pin and pin != previous.session_id:
                raise CompatError(
                    "此会话已绑定 Muse 旁支，请使用原旁支或新的会话 ID。", code="invalid_session"
                )
        audit.mode = mode
        tail = request.messages[request.leading_system_count :]
        thin = len(tail) == 1 or all(message.role == "tool" for message in tail)
        system_sent = bool(request.system or request.leading_system_count)
        system_hash = target.system_hash
        try:
            prefix_hash = messages_hash(request.messages)
            start = _incremental_start(request, target, previous)
            transcript = Transcript(request, policy)
            tools_hash = transcript.tools_hash
            repeat_limit = self.settings.api_tool_repeat_limit
            if repeat_limit and transcript.max_repeat >= repeat_limit:
                raise CompatError(
                    "同一工具调用（相同工具、相同参数）已连续出现 "
                    f"{transcript.max_repeat} 次，本轮未发送以避免死循环；"
                    "请换参数或检查客户端工具环境后新建会话重试。",
                    409,
                    "tool_loop_detected",
                )
            if target.explicit and previous is not None and thin:
                start = request.leading_system_count
                if not system_sent and previous.system_hash:
                    system_hash = previous.system_hash
            reuse = previous is not None and (
                target.explicit or start is not None or previous.session_id == pin
            )
            text, attachments = transcript.payload(
                limit,
                start=start,
                tools_changed=(
                    (reuse or mode == "main")
                    and previous is not None
                    and previous.tools_hash != tools_hash
                ),
                system_changed=previous is not None
                and system_sent
                and system_hash != previous.system_hash,
            )
            text.encode("utf-8")
        except (ValueError, RecursionError):
            raise CompatError("请检查消息与工具定义中的字符或 JSON 数值。") from None
        audit.input_tokens = transcript.input_tokens()

        if pin and (not target.explicit or previous is None):
            await self._before_send(lambda: self.sessions.pin(pin), request.protocol)
        if previous is not None and not reuse and mode == "side":
            await self.sessions.remove_locked(entry, previous)
            replaced_sid = previous.session_id

        title = (
            previous.title
            if reuse and previous is not None
            else "Main Chat"
            if mode == "main"
            else f"[API] {target.client} {target.key[:6]}"
        )
        can_rebuild = target.expose_id and mode == "side" and (reuse or target.explicit)
        defer_opening = can_rebuild or bool(policy.validators and policy.names)
        rebuilt = False
        if can_rebuild and reuse and previous is not None:
            # Check that a reused side chat still exists before dispatch. A later
            # explicit thread rejection covers deletion between this read and send.
            known = await self._before_send(self.muse.list_sessions, request.protocol)
            if not any(
                item.session_id == previous.session_id and not item.is_main for item in known
            ):
                await self.sessions.remove_locked(entry, previous)
                text, attachments = transcript.payload(limit, start=None)
                system_hash = target.system_hash
                rebuilt = True
        while True:
            new_thread = False
            if rebuilt:
                sid, owned = await self._create_side(title, request.protocol), True
                new_thread = True
            elif pin and not (target.explicit and reuse):
                sid, owned = pin, False
            elif mode == "main":
                sid, owned = None, False
            elif reuse and previous is not None:
                sid, owned = previous.session_id, previous.owned
            else:
                sid, owned = await self._create_side(title, request.protocol), True
                new_thread = True
            draft = self._record(
                target.key,
                target.conversation_id,
                target.owner,
                sid,
                mode,
                title,
                target.client,
                target.display_model,
                request.protocol,
                owned,
                previous,
                rebuilt=rebuilt,
            )
            registered = False
            try:
                # Clear the prefix before sending: if delivery is uncertain, a later
                # client request cannot infer successful synchronization from this draft.
                await self.sessions.save(entry, draft)
                registered = True
                opened = TurnReady(
                    target,
                    mode,
                    sid,
                    audit.input_tokens,
                    rebuilt or (target.expose_id and new_thread and replaced_sid is not None),
                    context_lost=rebuilt and thin and previous is not None and previous.turns > 0,
                )
                if not defer_opening:
                    ready.set_result(opened)
                try:
                    reply = await self._reply(text, sid, attachments)
                except _UPSTREAM as exc:
                    if not (can_rebuild and not rebuilt and thread_rejected(exc)):
                        raise
                    await self.sessions.remove_locked(entry, draft)
                    text, attachments = transcript.payload(limit, start=None)
                    system_hash = target.system_hash
                    rebuilt = True
                    continue
                result = await self._validated_result(
                    reply, sid, policy, audit.input_tokens, repairs, limit
                )
                audit.output_tokens = result.output_tokens
                if mode != "ephemeral":
                    now = utc_now()
                    assistant = assistant_history(result, request)
                    await self.sessions.save(
                        entry,
                        draft.model_copy(
                            update={
                                "turns": draft.turns + 1,
                                "last_used_at": now,
                                "expires_at": expiry(now, self.settings.api_side_idle_hours),
                                "synced": len(request.messages),
                                "prefix_hash": prefix_hash,
                                "system_hash": system_hash,
                                "tools_hash": tools_hash,
                                "reply_hash": messages_hash(assistant),
                                "reply_count": len(assistant),
                            }
                        ),
                    )
                if not ready.done():
                    ready.set_result(opened)
                return result
            finally:
                if mode == "ephemeral" or (new_thread and not registered):
                    await self._remove_temporary(entry, draft)


def _incremental_start(
    request: CompatRequest, target: TurnTarget, previous: SessionRecord | None
) -> int | None:
    if (
        previous is None
        or not previous.synced
        or previous.system_hash != target.system_hash
        or (target.pin and target.pin != previous.session_id)
        or len(request.messages) <= previous.synced
        or previous.prefix_hash != messages_hash(request.messages[: previous.synced])
    ):
        return None
    start = previous.synced
    matched_end = start + previous.reply_count
    if previous.reply_count and previous.reply_hash == messages_hash(
        request.messages[start:matched_end]
    ):
        return matched_end
    return start
