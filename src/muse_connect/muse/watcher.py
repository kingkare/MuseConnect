"""Track watched session cursors and dispatch unhandled Muse events."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from typing import Any

from muse_connect.models import ApprovalRequest, MuseMessage, SessionBinding, utc_now
from muse_connect.muse.base import MuseAuthError, MuseClient
from muse_connect.store import StateStore

_LOG = logging.getLogger(__name__)
_CURSOR_KEY = "muse:main_last_seq"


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
        self._is_yolo_enabled = is_yolo_enabled
        self._auth_alerted = False
        self._failures = 0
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
        self._wake_event.set()

    async def _run(self) -> None:
        while True:
            ceiling = max(60.0, self.poll_interval)
            delay = min(ceiling, self.poll_interval * 2**self._failures)
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
            except TimeoutError:
                pass
            self._wake_event.clear()
            await self.poll_once()

    async def _load_cursor(self) -> int:
        stored = await self.store.get_kv(_CURSOR_KEY)
        if stored is not None:
            with suppress(ValueError):
                seq = int(stored)
                if seq >= 0:
                    return seq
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

    async def _poll_main(self, *, include_quoted: bool, push_enabled: bool) -> None:
        if self.main_last_seq is None:
            self.main_last_seq = await self._load_cursor()
        cursor = self.main_last_seq
        result = await self.muse.poll_session_events(None, cursor, include_quoted=include_quoted)
        for msg in sorted(result.messages, key=lambda item: item.seq):
            if msg.seq <= cursor:
                continue
            marked = await self.store.mark_event_handled(
                f"main:seq:{msg.seq}", origin_channel="watcher"
            )
            if marked and push_enabled:
                await self.on_proactive_message(msg)
                self.forwarded_count += 1
        if result.safe_cursor > cursor:
            await self.store.set_kv(_CURSOR_KEY, str(result.safe_cursor))
            self.main_last_seq = result.safe_cursor

    async def _poll_bound_sessions(self, *, include_quoted: bool, push_enabled: bool) -> None:
        watch_bound = bool(self._should_watch_bound_sessions and self._should_watch_bound_sessions())
        on_message = self._on_bound_session_message
        if not watch_bound or on_message is None:
            self.watched_sessions_count = 1
            return

        by_session: dict[str, list[SessionBinding]] = {}
        for binding in await self.store.list_bindings():
            if (sid := binding.muse_session_id) is not None:
                by_session.setdefault(sid, []).append(binding)

        self.watched_sessions_count = 1 + len(by_session)
        for sid, bindings in by_session.items():
            try:
                key = f"muse:session_last_seq:{sid}"
                stored = await self.store.get_kv(key)
                if stored is None:
                    await self._snapshot_cursor(sid, key)
                    continue
                cursor = int(stored)
                result = await self.muse.poll_session_events(sid, cursor, include_quoted=include_quoted)
                for msg in sorted(result.messages, key=lambda item: item.seq):
                    if msg.seq <= cursor:
                        continue
                    marked = await self.store.mark_event_handled(
                        f"session:{sid}:seq:{msg.seq}", origin_channel="watcher"
                    )
                    if marked and push_enabled:
                        for binding in bindings:
                            await on_message(binding, msg)
                        self.forwarded_count += 1
                if result.safe_cursor > cursor:
                    await self.store.set_kv(key, str(result.safe_cursor))
            except MuseAuthError:
                raise
            except Exception as exc:
                _LOG.warning("Muse watcher skipped side chat %r (%s)", sid, type(exc).__name__)

    async def _poll(self) -> None:
        try:
            include_quoted = (
                True if self._should_include_quoted is None else bool(self._should_include_quoted())
            )
            push_enabled = True if self._is_push_enabled is None else bool(self._is_push_enabled())
            await self._poll_main(include_quoted=include_quoted, push_enabled=push_enabled)
            await self._poll_bound_sessions(include_quoted=include_quoted, push_enabled=push_enabled)

            yolo = bool(self._is_yolo_enabled and self._is_yolo_enabled())
            for approval in await self.muse.list_pending_approvals():
                marked = await self.store.mark_event_handled(
                    f"approval:{approval.approval_id}", origin_channel="watcher"
                )
                if marked or yolo:
                    await self.on_approval(approval)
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
        else:
            self.last_error = None
            self._auth_alerted = False
            self._failures = 0
        finally:
            self.last_poll_at = utc_now()
