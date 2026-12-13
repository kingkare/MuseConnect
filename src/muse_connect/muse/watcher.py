"""Track watched session cursors and dispatch unhandled Muse events."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any

from muse_connect.core.diagnostics import failure_fields
from muse_connect.models import (
    ApprovalRequest,
    MuseMessage,
    PollEventsResult,
    SessionBinding,
    utc_now,
)
from muse_connect.muse.approvals import ApprovalMonitor, ApprovalReadError
from muse_connect.muse.base import MuseAuthError, MuseClient
from muse_connect.muse.followups import FollowupMessage
from muse_connect.store import StateStore

if TYPE_CHECKING:
    from muse_connect.core.router import MessageRouter

_LOG = logging.getLogger(__name__)
_CURSOR_KEY = "muse:main_last_seq"


class WatcherGateway:
    """Coordinate watcher reads with the router's in-flight Muse turns."""

    def __init__(self, router: MessageRouter) -> None:
        self.router = router

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return (await self.poll_session_events(None, after_seq, include_quoted=False)).messages

    async def poll_session_events(
        self, session_id: str | None, after_seq: int, *, include_quoted: bool = True
    ) -> PollEventsResult:
        return await self.router.poll_session_for_watcher(
            session_id, after_seq, include_quoted=include_quoted
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.router.muse, name)


class MuseWatcher:
    def __init__(
        self,
        muse: MuseClient,
        store: StateStore,
        *,
        on_proactive_message: Callable[[MuseMessage], Awaitable[None]],
        on_approval: Callable[[ApprovalRequest], Awaitable[None]],
        on_auth_error: Callable[[str], Awaitable[None]],
        poll_interval: float = 2.5,
        should_include_quoted: Callable[[], bool] | None = None,
        should_watch_bound_sessions: Callable[[], bool] | None = None,
        on_bound_session_message: Callable[[SessionBinding, MuseMessage], Awaitable[None]] | None = None,
        is_push_enabled: Callable[[], bool] | None = None,
        is_yolo_enabled: Callable[[], bool] | None = None,
        followup_cursors: Callable[[], dict[str | None, int]] | None = None,
        on_followup: Callable[[FollowupMessage], Awaitable[bool]] | None = None,
    ) -> None:
        self.muse = muse
        self.store = store
        self.on_proactive_message = on_proactive_message
        self.on_approval = on_approval
        self.on_auth_error = on_auth_error
        self.poll_interval = max(0.01, poll_interval)
        self.main_last_seq: int | None = None
        self.last_poll_at: datetime | None = None
        self.last_error: str | None = None
        self.watched_sessions_count: int = 1
        self.forwarded_count: int = 0
        self._should_include_quoted = should_include_quoted
        self._should_watch_bound_sessions = should_watch_bound_sessions
        self._on_bound_session_message = on_bound_session_message
        self._is_push_enabled = is_push_enabled
        self.approvals = ApprovalMonitor(store, is_yolo_enabled or (lambda: False))
        self._followup_cursors = followup_cursors
        self._on_followup = on_followup
        self._auth_alerted = False
        self._failures = 0
        self._failed_sessions: set[str] = set()
        self._poll_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            # Snapshot the cursor before returning so messages created after startup are new.
            await self.poll_once()
            if self._task is None:
                self._task = asyncio.create_task(self._run(), name="muse-watcher")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def wake(self) -> None:
        self._failures = 0
        self._auth_alerted = False
        self.approvals.wake()
        self._wake_event.set()

    async def _run(self) -> None:
        while True:
            ceiling = max(60.0, self.poll_interval)
            delay = min(ceiling, self.poll_interval * 2**self._failures)
            # Keep the wait in this task: on Python 3.11 wait_for can swallow a
            # simultaneous stop() when its child has just handled a wake().
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._wake_event.wait()
            self._wake_event.clear()
            await self.poll_once()

    async def _load_cursor(self) -> int:
        stored = await self.store.get_kv(_CURSOR_KEY)
        if stored is not None:
            with suppress(ValueError):
                seq = int(stored)
                if seq >= 0:
                    return seq
        if self._followup_cursors:
            baseline = self._followup_cursors().get(None)
            if baseline is not None:
                return baseline
        return await self._snapshot_cursor(None, _CURSOR_KEY)

    async def _snapshot_cursor(self, session_id: str | None, key: str) -> int:
        latest = await self.muse.get_history(session_id=session_id, limit=1)
        seq = max((msg.seq for msg in latest), default=0)
        await self.store.set_kv(key, str(seq))
        return seq

    async def poll_now(self) -> dict[str, Any]:
        # Take the baseline under the same lock as the background poll.
        async with self._poll_lock:
            self._failures = 0
            before = self.forwarded_count
            await self._poll()
            return {
                "ok": self.last_error is None,
                "forwarded": self.forwarded_count - before,
                "watched_sessions": self.watched_sessions_count,
                "last_poll_at": self.last_poll_at.isoformat() if self.last_poll_at else None,
                "error": self.last_error,
            }

    async def poll_once(self) -> None:
        async with self._poll_lock:
            await self._poll()

    async def _poll_session(
        self,
        sid: str | None,
        cursor: int,
        *,
        include_quoted: bool,
        push_enabled: bool,
        bindings: list[SessionBinding] | None = None,
    ) -> int:
        result = await self.muse.poll_session_events(sid, cursor, include_quoted=include_quoted)
        prefix = "main" if sid is None else f"session:{sid}"
        safe = result.safe_cursor
        deferred: set[str] = set()
        for msg in sorted(result.messages, key=lambda item: item.seq):
            if msg.seq <= cursor:
                continue
            key = f"{prefix}:seq:{msg.seq}"
            if isinstance(msg, FollowupMessage):
                if await self.store.is_event_handled(key):
                    continue
                if (
                    msg.origin in deferred
                    or not self._on_followup
                    or not await self._on_followup(msg)
                ):
                    # Keep this chat ordered without stalling other chats or approvals.
                    deferred.add(msg.origin)
                    safe = min(safe, msg.seq - 1)
                    continue
                await self.store.mark_event_handled(
                    key, origin_channel=msg.origin.partition(":")[0]
                )
                continue
            marked = await self.store.mark_event_handled(key, origin_channel="watcher")
            if marked and push_enabled:
                if sid is None:
                    await self.on_proactive_message(msg)
                elif self._on_bound_session_message and bindings:
                    for binding in bindings:
                        await self._on_bound_session_message(binding, msg)
                self.forwarded_count += 1
        return safe

    async def _poll_main(self, *, include_quoted: bool, push_enabled: bool) -> None:
        if self.main_last_seq is None:
            self.main_last_seq = await self._load_cursor()
        cursor = await self._poll_session(
            None, self.main_last_seq, include_quoted=include_quoted, push_enabled=push_enabled
        )
        if cursor > self.main_last_seq:
            await self.store.set_kv(_CURSOR_KEY, str(cursor))
            self.main_last_seq = cursor

    async def _poll_bound_sessions(self, *, include_quoted: bool, push_enabled: bool) -> None:
        watch_bound = bool(
            self._should_watch_bound_sessions and self._should_watch_bound_sessions()
        )
        direct = self._followup_cursors() if self._followup_cursors else {}
        if not self._on_bound_session_message:
            watch_bound = False
        if not watch_bound and not direct:
            self.watched_sessions_count = 1
            self._failed_sessions.clear()
            return

        by_session: dict[str, list[SessionBinding]] = {}
        if watch_bound:
            for binding in await self.store.list_bindings():
                if (sid := binding.muse_session_id) is not None:
                    by_session.setdefault(sid, []).append(binding)
        for sid in direct:
            if sid is not None:
                by_session.setdefault(sid, [])

        self.watched_sessions_count = 1 + len(by_session)
        self._failed_sessions.intersection_update(by_session)
        for sid, bindings in by_session.items():
            try:
                key = f"muse:session_last_seq:{sid}"
                stored = await self.store.get_kv(key)
                if stored is None and sid not in direct:
                    await self._snapshot_cursor(sid, key)
                else:
                    # For newly created chats, history can already contain the second reply.
                    cursor = int(stored) if stored is not None else direct[sid]
                    safe = await self._poll_session(
                        sid,
                        cursor,
                        include_quoted=include_quoted,
                        push_enabled=push_enabled and bool(bindings),
                        bindings=bindings,
                    )
                    if stored is None or safe > cursor:
                        await self.store.set_kv(key, str(safe))
            except MuseAuthError:
                raise
            except Exception as exc:
                if sid not in self._failed_sessions:
                    self._failed_sessions.add(sid)
                    _LOG.warning("Muse watcher skipped side chat %r (%s)", sid, type(exc).__name__)
                    await self._network_event("Muse 子对话轮询失败", "WATCH_SIDE_FAILED", sid, exc)
            else:
                if sid in self._failed_sessions:
                    self._failed_sessions.remove(sid)
                    await self._network_event("Muse 子对话轮询已恢复", "WATCH_SIDE_RECOVERED", sid)

    async def _network_event(
        self, title: str, code: str, sid: str | None = None, error: Exception | None = None
    ) -> None:
        # A full or temporarily locked database must not stop the polling task.
        with suppress(sqlite3.Error):
            await self.store.record_activity(
                level="success" if error is None else "warn",
                kind="network",
                title=title,
                session_id=sid,
                metadata={"code": code, **(failure_fields(error) if error else {})},
            )

    async def read_approvals(self) -> list[ApprovalRequest]:
        return await self.approvals.read(self.muse)

    async def _poll_approvals(self) -> None:
        if self.approvals.retry_in:
            return
        try:
            pending = await self.read_approvals()
        except ApprovalReadError:
            # The monitor already scheduled a retry. Chat polling stays on its own cadence.
            return
        for approval in pending:
            # A failed automatic decision must still be eligible for manual notification
            # if the administrator subsequently turns YOLO off.
            if self.approvals.yolo() or await self.store.mark_event_handled(
                f"approval:{approval.approval_id}", origin_channel="watcher"
            ):
                await self.on_approval(approval)

    async def _poll(self) -> None:
        try:
            include_quoted = (
                True if self._should_include_quoted is None else bool(self._should_include_quoted())
            )
            push_enabled = True if self._is_push_enabled is None else bool(self._is_push_enabled())
            await self._poll_main(include_quoted=include_quoted, push_enabled=push_enabled)
            await self._poll_bound_sessions(include_quoted=include_quoted, push_enabled=push_enabled)

            await self._poll_approvals()
        except MuseAuthError as exc:
            self.last_error = str(exc)
            self._failures = min(6, self._failures + 1)
            if not self._auth_alerted:
                self._auth_alerted = True
                try:
                    await self.on_auth_error(self.last_error)
                except Exception as error:
                    _LOG.warning("Muse auth alert failed (%s)", type(error).__name__)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._failures = min(6, self._failures + 1)
            _LOG.warning("Muse watcher will retry (%s)", type(exc).__name__)
            if self._failures == 1:
                await self._network_event("Muse 消息轮询失败", "WATCH_POLL_FAILED", error=exc)
        else:
            if self._failures and not self._auth_alerted:
                await self._network_event("Muse 消息轮询已恢复", "WATCH_POLL_RECOVERED")
            self.last_error = None
            self._auth_alerted = False
            self._failures = 0
        finally:
            self.last_poll_at = utc_now()
