"""Correlate later history events with the chat that submitted a prompt."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic

from pydantic import Field

from muse_connect.models import MuseMessage


@dataclass(frozen=True)
class FollowupTarget:
    origin: str
    links_only: bool = False


# The router chooses which late events belong to a direct reply.
followup_target: ContextVar[FollowupTarget | None] = ContextVar("followup_target", default=None)


class FollowupMessage(MuseMessage):
    origin: str = Field(exclude=True)


@dataclass
class ReplyWindow:
    target: FollowupTarget
    baseline: int
    expires: float
    ids: set[str]
    last_prompt: int
    next_prompt: int | None = None
    media_retries: set[int] = field(default_factory=set)
    pending: set[int] = field(default_factory=set)


class ReplyWindows:
    """Only keep IDs and sequence bounds, never prompts, files or callback URLs."""

    def __init__(self) -> None:
        self._sessions: dict[str | None, list[ReplyWindow]] = {}

    def active(self, sid: str | None, *, after_seq: int | None = None) -> bool:
        windows = self._sessions.get(sid)
        if windows is None:
            return False
        if after_seq is not None:
            for window in windows:
                window.pending = {seq for seq in window.pending if seq > after_seq}
        now = monotonic()
        windows[:] = [window for window in windows if window.expires > now or window.pending]
        if not windows:
            del self._sessions[sid]
        return bool(windows)

    def cursors(self) -> dict[str | None, int]:
        return {
            sid: self._sessions[sid][0].baseline for sid in list(self._sessions) if self.active(sid)
        }

    def remember(
        self,
        sid: str | None,
        target: FollowupTarget,
        *,
        baseline: int,
        timeout: float,
        ids: set[str],
        last_prompt: int,
        next_prompt: int | None,
    ) -> None:
        self.active(sid)
        windows = self._sessions.setdefault(sid, [])
        windows.append(
            ReplyWindow(target, baseline, monotonic() + timeout, ids, last_prompt, next_prompt)
        )

    def user_message(self, sid: str | None, seq: int) -> None:
        # Explicit references can cross turns. An unquoted bubble cannot.
        for window in self._sessions.get(sid, ()):
            if seq > window.last_prompt and (
                window.next_prompt is None or seq < window.next_prompt
            ):
                window.next_prompt = seq

    def match(
        self, sid: str | None, seq: int, mid: str, target: str, *, push: bool
    ) -> ReplyWindow | None:
        if push:
            return None
        now = monotonic()
        for window in reversed(self._sessions.get(sid, ())):
            # Retain the destination of an already observed reply until acknowledged,
            # even if the channel was offline when the matching window expired.
            if seq in window.pending:
                return window
            if seq <= window.baseline or window.expires <= now:
                continue
            if target:
                if target not in window.ids:
                    continue
            elif mid not in window.ids and not (
                window.last_prompt
                and seq > window.last_prompt
                and (window.next_prompt is None or seq < window.next_prompt)
            ):
                continue
            if mid:
                window.ids.add(mid)
            return window
        return None
