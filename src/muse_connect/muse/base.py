"""Abstract MuseClient interface shared by real muse-cli gateway and mock gateway."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from muse_connect.models import (
    ApprovalRequest,
    Attachment,
    GatewayStatus,
    MuseActivityInfo,
    MuseConnectorInfo,
    MuseFileInfo,
    MuseGoalInfo,
    MuseMailInfo,
    MuseMessage,
    MuseOverviewInfo,
    MuseReply,
    MuseSearchHit,
    MuseSession,
    MuseTaskInfo,
    PollEventsResult,
)


class MuseError(Exception):
    """Base error for Muse upstream interactions."""


class MuseAuthError(MuseError):
    """Raised when hatch_sess cookie is missing, invalid, or expired."""


class MuseGatewayError(MuseError):
    """Raised for transport, RPC, or session errors."""


ProgressCallback = Callable[[str], Awaitable[None]]
# A Muse session can be shared by multiple IM chats, web, ACP and the compat API.
interjection_origin: ContextVar[str | None] = ContextVar("interjection_origin", default=None)


@contextmanager
def interjection_scope(origin: str | None) -> Iterator[None]:
    token = interjection_origin.set(origin)
    try:
        yield
    finally:
        interjection_origin.reset(token)


class MuseClient(ABC):
    """Unified async interface for talking to Meta muse.ai."""

    @abstractmethod
    async def connect(self) -> GatewayStatus:
        """Connect/authenticate with muse.ai (does not raise if cookie missing; updates status)."""

    @abstractmethod
    async def close(self) -> None:
        """Close gateway resources cleanly."""

    @abstractmethod
    async def get_status(self, refresh: bool = False) -> GatewayStatus:
        """Return current connection & auth status."""

    @abstractmethod
    async def update_cookie(self, raw_cookie: str) -> GatewayStatus:
        """Validate, persist (mode 0600), and hot-reload hatch_sess cookie."""

    @abstractmethod
    async def list_sessions(self) -> list[MuseSession]:
        """List main chat + non-archived side chats."""

    @abstractmethod
    async def create_session(self, title: str = "") -> MuseSession:
        """Create a new side chat thread."""

    @abstractmethod
    async def get_history(self, session_id: str | None = None, limit: int = 20) -> list[MuseMessage]:
        """Fetch recent messages for main chat (session_id=None) or a side chat."""

    @abstractmethod
    async def send_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MuseReply:
        """Send text + optional attachments and wait for the complete reply + generated media."""

    async def interject(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
    ) -> bool:
        """Send into the current turn; return False if no message was sent."""
        return False

    @abstractmethod
    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        """Return new assistant messages in main chat with seq > after_seq."""

    async def poll_session_events(
        self,
        session_id: str | None,
        after_seq: int,
        *,
        include_quoted: bool = True,
    ) -> PollEventsResult:
        """Return completed assistant messages with seq > after_seq and a safe cursor."""
        if session_id is None:
            messages = await self.poll_main_events(after_seq)
            safe_cursor = max((m.seq for m in messages), default=after_seq)
            return PollEventsResult(messages=messages, safe_cursor=safe_cursor)
        return PollEventsResult(messages=[], safe_cursor=after_seq)

    @abstractmethod
    async def list_pending_approvals(self) -> list[ApprovalRequest]:
        """Fetch currently pending Muse human approval requests."""

    @abstractmethod
    async def decide_approval(self, approval_id: str, decision: str) -> ApprovalRequest:
        """Submit an approval decision (e.g., approve/yes or deny/no)."""

    async def get_overview_info(self) -> MuseOverviewInfo:
        """Fetch aggregated Muse account & VM overview metrics."""
        status = await self.get_status()
        sessions = await self.list_sessions() if status.authenticated else []
        approvals = await self.list_pending_approvals() if status.authenticated else []
        return MuseOverviewInfo(
            vm_id=status.vm_id,
            identity=status.identity,
            session_count=len(sessions),
            unread_count=0,
            pending_approvals_count=len(approvals),
        )

    async def list_tasks(self) -> list[MuseTaskInfo]:
        """List scheduled tasks configured in Muse."""
        return []

    async def list_goals(self) -> list[MuseGoalInfo]:
        """List personal goals in Muse."""
        return []

    async def get_mail_info(self, limit: int = 10) -> MuseMailInfo:
        """Fetch Muse Mail mailbox address and recent threads."""
        return MuseMailInfo(available=False, note="当前网关不支持查询 Muse Mail。")

    async def list_connectors(self, *, connected_only: bool = True) -> list[MuseConnectorInfo]:
        """List connected (or all) external Muse integrations."""
        return []

    async def list_cloud_activity(self, limit: int = 10) -> list[MuseActivityInfo]:
        """Fetch recent cloud agent activity entries."""
        return []

    async def search_messages(
        self, query: str, *, session_id: str | None = None, limit: int = 10
    ) -> list[MuseSearchHit]:
        """Search message history across Muse chats (or one side chat)."""
        return []

    async def list_session_files(
        self, session_id: str | None = None, limit: int = 15
    ) -> list[MuseFileInfo]:
        """List generated images/files in the given session."""
        return []

    async def upload_file(
        self,
        local_path: Path,
        filename: str,
        *,
        mime_type: str = "application/octet-stream",
    ) -> MuseFileInfo:
        """Upload a local file directly into Muse's cloud workspace."""
        raise MuseGatewayError("当前网关不支持上传文件。")
