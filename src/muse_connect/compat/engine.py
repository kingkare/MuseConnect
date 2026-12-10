"""Run one compatibility turn, including state commit after client disconnects."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from fastapi import FastAPI

from muse_connect.acp.transport import create_muse_thread
from muse_connect.compat.prompt import ToolPolicy, Transcript, assistant_history, parse_reply
from muse_connect.compat.schema import (
    CompatError,
    CompatRequest,
    CompatResult,
    Protocol,
    messages_hash,
)
from muse_connect.compat.sessions import CLEANUP_INTERVAL, CompatSessions, SessionRecord
from muse_connect.config import ApiMode
from muse_connect.models import utc_now
from muse_connect.muse.base import MuseAuthError, MuseError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError

if TYPE_CHECKING:
    from muse_connect.config import Settings
    from muse_connect.core.router import MessageRouter
    from muse_connect.muse.base import MuseClient
    from muse_connect.store import StateStore


_T = TypeVar("_T")
_Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]
_LOG = logging.getLogger(__name__)


def gateway_error(exc: Exception) -> CompatError:
    if isinstance(exc, MuseAuthError):
        return CompatError("Muse Cookie 已失效或未配置，请在控制台更新。", 401, "muse_auth_error")
    if isinstance(exc, TimeoutError):
        return CompatError("等待 Muse 回复超时，请重试。", 504, "muse_timeout")
    if isinstance(exc, (ProxyRequiredError, ProxyValidationError)) or isinstance(
        exc.__cause__, (ProxyRequiredError, ProxyValidationError)
    ):
        return CompatError("Muse 出站请求受代理限制，请检查代理设置。", 502, "muse_proxy_error")
    return CompatError("Muse 请求失败，请检查网关连接后重试。", 502, "muse_gateway_error")


@dataclass(frozen=True, slots=True)
class TurnTarget:
    key: str
    mode: ApiMode
    system_hash: str
    client: str
    display_model: str
    pin: str


@dataclass(frozen=True, slots=True)
class TurnReady:
    target: TurnTarget
    session_id: str | None
    input_tokens: int

    @property
    def headers(self) -> dict[str, str]:
        return {
            "X-Muse-Session-Id": self.session_id or "",
            "X-Muse-Conversation": self.target.key,
            "X-Muse-Mode": self.target.mode,
        }


@dataclass(slots=True)
class RequestAudit:
    protocol: Protocol
    mode: ApiMode
    started: float = field(default_factory=monotonic)
    key: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    authorized: bool = False


class CompatEngine:
    def __init__(
        self, settings: Settings, store: StateStore, muse: MuseClient, router: MessageRouter
    ) -> None:
        self.settings = settings
        self.store = store
        self.muse = muse
        self.router = router
        self.sessions = CompatSessions(store, muse)
        self.requests_total = self.active_requests = self.errors_total = 0
        self._jobs: set[asyncio.Task[Any]] = set()
        self._auto_cleanup: asyncio.Task[None] | None = None
        self._next_cleanup = 0.0
        self._closing = False

    def lifespan(self, inner: _Lifespan | None) -> _Lifespan:
        @asynccontextmanager
        async def run(app: FastAPI) -> AsyncIterator[None]:
            async with inner(app) if inner is not None else nullcontext():
                self._closing = False
                try:
                    yield
                finally:
                    # Detached turns must commit before the runtime closes Muse/SQLite.
                    self._closing = True
                    if self._jobs:
                        await asyncio.gather(*self._jobs, return_exceptions=True)

        return run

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

    async def finish(self, audit: RequestAudit, failed: bool) -> None:
        self.active_requests -= 1
        self.errors_total += int(failed)
        try:
            await self.store.record_activity(
                level="error" if failed else "success",
                kind="api",
                title=f"API · {audit.protocol} · {audit.mode}",
                channel="web",
                metadata={
                    "conversation_key": audit.key[:8],
                    "model": audit.model,
                    "mode": audit.mode,
                    "duration_ms": round((monotonic() - audit.started) * 1000),
                    "input_tokens": audit.input_tokens,
                    "output_tokens": audit.output_tokens,
                },
            )
        except Exception:
            _LOG.warning("兼容 API 活动记录写入失败。")
        if audit.authorized:
            self._maybe_cleanup()

    def _maybe_cleanup(self) -> None:
        hours = self.settings.api_side_idle_hours
        now = monotonic()
        if self._closing or not hours or now < self._next_cleanup:
            return
        if self._auto_cleanup is not None and not self._auto_cleanup.done():
            return
        self._next_cleanup = now + CLEANUP_INTERVAL.total_seconds()
        self._auto_cleanup = self._spawn(self._cleanup(hours))

    async def _cleanup(self, hours: int) -> None:
        try:
            await self.sessions.cleanup(hours, auto=True)
        except Exception:
            _LOG.warning("兼容 API 自动清理未完成。")

    def start(
        self, request: CompatRequest, target: TurnTarget, audit: RequestAudit
    ) -> tuple[asyncio.Future[TurnReady | None], asyncio.Task[CompatResult]]:
        ready: asyncio.Future[TurnReady | None] = asyncio.get_running_loop().create_future()
        policy = ToolPolicy(request, self.settings.api_tools_enabled)
        task = self._spawn(
            self._run(policy, target, self.settings.api_max_prompt_chars, audit, ready)
        )
        return ready, task

    async def _run(
        self,
        policy: ToolPolicy,
        target: TurnTarget,
        limit: int,
        audit: RequestAudit,
        ready: asyncio.Future[TurnReady | None],
    ) -> CompatResult:
        failed = True
        entry = target.key if target.mode != "ephemeral" else f"ephemeral:{uuid4().hex}"
        try:
            async with self.sessions.lock(entry):
                result = await self._send(policy, target, limit, audit, ready, entry)
            failed = False
            return result
        except CompatError:
            raise
        except (MuseError, ProxyRequiredError, ProxyValidationError, TimeoutError) as exc:
            raise gateway_error(exc) from None
        except Exception:
            _LOG.error("兼容 API 请求处理失败。")
            raise CompatError("兼容 API 暂时不可用，请重试。", 500) from None
        finally:
            if not ready.done():
                ready.set_result(None)
            await self.finish(audit, failed)

    async def _send(
        self,
        policy: ToolPolicy,
        target: TurnTarget,
        limit: int,
        audit: RequestAudit,
        ready: asyncio.Future[TurnReady | None],
        entry: str,
    ) -> CompatResult:
        request, pin = policy.request, target.pin
        mode = target.mode
        ephemeral = mode == "ephemeral"
        previous = None if ephemeral else await self.sessions.get(entry)
        try:
            prefix_hash = messages_hash(request.messages)
            start = _incremental_start(request, target, previous)
            transcript = Transcript(request, policy)
            tools_hash = transcript.tools_hash
        except (ValueError, RecursionError):
            raise CompatError("请检查消息与工具定义中的字符或 JSON 数值。") from None
        text, attachments = transcript.payload(
            limit,
            start=start,
            tools_changed=previous is not None and previous.tools_hash != tools_hash,
        )
        audit.input_tokens = transcript.input_tokens()

        title = "Main Chat" if mode == "main" else f"[API] {target.client} {target.key[:6]}"
        if pin:
            await self.sessions.pin(pin)
        reuse = previous is not None and (start is not None or previous.session_id == pin)
        if previous is not None and not reuse and mode == "side":
            await self.sessions.remove_locked(entry, previous)

        sid = None
        owned = False
        new_thread = False
        if pin:
            sid = pin
        elif mode != "main":
            if reuse and previous is not None:
                sid, owned = previous.session_id, previous.owned
            else:
                sid = (await create_muse_thread(self.muse, title)).session_id
                owned = new_thread = True

        now = utc_now()
        draft = SessionRecord(
            conversation_key=target.key,
            session_id=sid,
            mode=mode,
            title=title,
            client=target.client,
            model=target.display_model,
            protocol=request.protocol,
            turns=previous.turns if previous is not None else 0,
            created_at=previous.created_at if previous is not None else now,
            last_used_at=now,
            owned=owned,
        )
        registered = False
        try:
            # Clear the old prefix before sending. If delivery is uncertain after a
            # timeout or restart, the next attempt replays instead of appending.
            await self.sessions.save(entry, draft)
            registered = True
            ready.set_result(TurnReady(target, sid, audit.input_tokens))
            reply = await self.router.send_from_web(
                text, session_id=sid, attachments=attachments or None
            )
            if reply.timed_out and not (reply.text.strip() or reply.attachments or reply.choices):
                raise TimeoutError
            result = parse_reply(reply.text, policy, audit.input_tokens)
            audit.output_tokens = result.output_tokens
            if not ephemeral:
                assistant = assistant_history(result, request)
                await self.sessions.save(
                    entry,
                    draft.model_copy(
                        update={
                            "turns": draft.turns + 1,
                            "last_used_at": utc_now(),
                            "synced": len(request.messages),
                            "prefix_hash": prefix_hash,
                            "system_hash": target.system_hash,
                            "tools_hash": tools_hash,
                            "reply_hash": messages_hash(assistant),
                            "reply_count": len(assistant),
                        }
                    ),
                )
            return result
        finally:
            if ephemeral or (new_thread and not registered):
                try:
                    await self.sessions.remove_locked(entry, draft)
                except Exception:
                    _LOG.warning("API 临时旁支回收未完成。")


def _incremental_start(
    request: CompatRequest, target: TurnTarget, previous: SessionRecord | None
) -> int | None:
    if (
        previous is None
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
