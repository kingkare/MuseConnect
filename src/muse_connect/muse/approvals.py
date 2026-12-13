"""Approval reads have their own health and retry schedule, independent of chat."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from math import ceil
from time import monotonic

from muse_connect.core.diagnostics import MuseRequestError
from muse_connect.models import ApprovalRequest, utc_now
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError
from muse_connect.store import StateStore

READ_TIMEOUT = 5


class UnavailableApprovals(list[ApprovalRequest]):
    """Empty for clients that treat Sentinel as optional; retain its status for diagnostics."""

    def __init__(self, status: int):
        super().__init__()
        self.status = status


class ApprovalReadError(MuseRequestError):
    def __init__(self, *, timeout: bool = False, status: int | None = None):
        super().__init__(
            "Muse 读取审批超时" if timeout else "Muse 审批服务暂不可用",
            timeout=timeout,
            status=status,
        )


class ApprovalDecisionError(MuseRequestError):
    def __init__(self, *, timeout: bool = False, status: int | None = None):
        super().__init__(
            "Muse 提交审批超时" if timeout else "Muse 暂未确认审批结果。",
            timeout=timeout,
            status=status,
        )


def retry_delay(failures: int) -> int:
    return min(30, 2 ** min(failures, 5))


class ApprovalMonitor:
    """One reader per account. Only simultaneous callers share a successful list."""

    def __init__(self, store: StateStore, yolo: Callable[[], bool]):
        self.store = store
        self.yolo = yolo
        self._lock = asyncio.Lock()
        self._rows: list[ApprovalRequest] | None = None
        self._error: ApprovalReadError | None = None
        self._generation = 0
        self._retry_at = 0.0
        self.failures = 0
        self.last_success_at = None

    @property
    def retry_in(self) -> int:
        return max(0, ceil(self._retry_at - monotonic()))

    @property
    def count(self) -> int | None:
        return len(self._rows) if self._rows is not None else None

    def wake(self) -> None:
        self._retry_at = 0.0
        self._rows = None

    def resolved(self, approval_id: str) -> None:
        if self._rows:
            self._rows = [row for row in self._rows if row.approval_id != approval_id]

    async def read(self, muse: MuseClient) -> list[ApprovalRequest]:
        generation = self._generation
        async with self._lock:
            if self._error and self.retry_in:
                raise ApprovalReadError(timeout=self._error.timeout, status=self._error.status_code)
            if self._rows is not None and self._generation != generation:
                return self._rows
            started = monotonic()
            try:
                rows = await muse.list_pending_approvals()
                if isinstance(rows, UnavailableApprovals):
                    raise ApprovalReadError(status=rows.status)
            except MuseAuthError:
                self._rows = None
                raise
            except (MuseError, TimeoutError) as exc:
                timeout = isinstance(exc, TimeoutError) or (
                    isinstance(exc, MuseRequestError) and exc.timeout
                )
                status = exc.status_code if isinstance(exc, MuseRequestError) else None
                self._rows = None
                self._error = ApprovalReadError(timeout=timeout, status=status)
                self.failures += 1
                delay = retry_delay(self.failures)
                self._retry_at = monotonic() + delay
                # Log the first failure and exponentially spaced updates, not every poll.
                if self.failures & (self.failures - 1) == 0:
                    await self.store.record_activity(
                        kind="approval",
                        level="warn",
                        title=str(self._error),
                        detail="后台将重新读取待审批项。"
                        if not self.yolo()
                        else "YOLO 保持开启，恢复后自动批准待处理请求。",
                        metadata={
                            "code": "APPROVAL_READ_TIMEOUT" if timeout else "APPROVAL_READ_FAILED",
                            "duration_ms": round((monotonic() - started) * 1000),
                            "timeout_sec": READ_TIMEOUT,
                            "status_code": status,
                            "failures": self.failures,
                            "retry_sec": delay,
                            "yolo": self.yolo(),
                        },
                    )
                raise ApprovalReadError(timeout=timeout, status=status) from None
            self.last_success_at = utc_now()
            self._rows = rows
            self._error = None
            self._retry_at = 0.0
            failures, self.failures = self.failures, 0
            if failures:
                await self.store.record_activity(
                    kind="approval",
                    level="success",
                    title="Muse 审批读取已恢复",
                    metadata={
                        "code": "APPROVAL_READ_RECOVERED",
                        "failures": failures,
                        "duration_ms": round((monotonic() - started) * 1000),
                        "count": len(rows),
                        "yolo": self.yolo(),
                    },
                )
            self._generation += 1
            return rows
