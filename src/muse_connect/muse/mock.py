"""Offline Muse simulator for the web console and channel integrations."""

from __future__ import annotations

import asyncio
import math
import mimetypes
import struct
import zlib
from datetime import timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import uuid4
from weakref import WeakValueDictionary

from muse_connect.config import Settings
from muse_connect.models import (
    ApprovalChoice,
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    GatewayStatus,
    MuseActivityInfo,
    MuseChoiceGroup,
    MuseConnectorInfo,
    MuseFileInfo,
    MuseGoalInfo,
    MuseMailInfo,
    MuseMailThreadInfo,
    MuseMessage,
    MuseOverviewInfo,
    MuseReply,
    MuseSearchHit,
    MuseSession,
    MuseTaskInfo,
    PollEventsResult,
    utc_now,
)
from muse_connect.muse.base import (
    MuseAuthError,
    MuseClient,
    MuseGatewayError,
    ProgressCallback,
    interjection_origin,
)
from muse_connect.muse.media import _save_media


def _preview_png() -> bytes:
    """A small mountain illustration, encoded with the standard library."""
    width, height = 192, 112
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # PNG row filter: none
        for x in range(width):
            if (x - 139) ** 2 + (y - 30) ** 2 <= 13**2:
                rgb = (255, 219, 156)
            elif y > 79 - 27 * math.sin(x / 32) + 9 * math.sin(x / 12):
                rgb = (27 + y // 4, 64 + y // 4, 89 + y // 4)
            else:
                rgb = (79 + y, 135 + y // 2, 176 + y // 3)
            rows.extend(rgb)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


class MockMuseGateway(MuseClient):
    def __init__(self, settings: Settings, *, profile_id: str = "") -> None:
        self.settings = settings
        self._status = GatewayStatus(
            connected=True,
            authenticated=True,
            mock_mode=True,
            cookie_present=True,
            vm_id=f"vm-mock-{profile_id}" if profile_id else "vm-mock-01",
            identity=f"demo-{profile_id[:6]}@muse.ai" if profile_id else "demo@muse.ai",
            last_checked_at=utc_now(),
        )
        self._seq = 0
        demo_session_id = "mock-research"
        self._sessions = {
            None: MuseSession(is_main=True, pinned=True),
            demo_session_id: MuseSession(session_id=demo_session_id, title="项目调研"),
        }
        self._histories: dict[str | None, list[MuseMessage]] = {sid: [] for sid in self._sessions}
        self._send_locks: WeakValueDictionary[str | None, asyncio.Lock] = WeakValueDictionary()
        self._turns: dict[str | None, tuple[str | None, list[MuseMessage]]] = {}
        self._approvals: dict[str, ApprovalRequest] = {}
        self._uploaded_files: list[MuseFileInfo] = []
        self._add_message(
            None, "assistant", "你好，我是 Muse。可以帮你整理信息，也可以试试说「画一张图」。"
        )
        self._add_message(
            demo_session_id, "assistant", "我们先列出调研目标，再按用户需求、竞品和验证方式整理。"
        )

    def _require_session(self, session_id: str | None) -> str | None:
        session_id = session_id or None
        if session_id not in self._sessions:
            raise MuseGatewayError("找不到该对话。")
        return session_id

    def _add_message(
        self,
        session_id: str | None,
        role: Literal["user", "assistant"],
        text: str,
        *,
        attachments: list[Attachment] | None = None,
        choices: list[MuseChoiceGroup] | None = None,
        is_commentary: bool = False,
    ) -> MuseMessage:
        self._seq += 1
        msg = MuseMessage(
            seq=self._seq,
            message_id=f"mock-msg-{self._seq}",
            session_id=session_id,
            role=role,
            text=text,
            is_commentary=is_commentary,
            attachments=[item.model_copy(deep=True) for item in attachments or []],
            choices=[item.model_copy(deep=True) for item in choices or []],
        )
        self._histories[session_id].append(msg)
        self._sessions[session_id].updated_at_ms = int(msg.created_at.timestamp() * 1000)
        return msg

    async def connect(self) -> GatewayStatus:
        self._status.connected = self._status.authenticated = True
        self._status.last_checked_at = utc_now()
        return self._status.model_copy()

    async def close(self) -> None:
        self._status.connected = self._status.authenticated = False

    async def get_status(self, refresh: bool = False) -> GatewayStatus:
        return await self.connect() if refresh else self._status.model_copy()

    async def update_cookie(self, raw_cookie: str) -> GatewayStatus:
        if raw_cookie.strip() in {"", "invalid"}:
            raise MuseAuthError("Cookie 校验失败，请提供有效的 hatch_sess。")
        return await self.connect()

    async def list_sessions(self) -> list[MuseSession]:
        return [session for session in await self.list_console_sessions() if not session.archived]

    async def list_console_sessions(self) -> list[MuseSession]:
        sessions = sorted(self._sessions.values(), key=lambda s: (not s.is_main, not s.pinned, -s.updated_at_ms))
        return [s.model_copy() for s in sessions]

    async def update_session(self, session_id: str, action: str, title: str = "") -> None:
        session = self._sessions[self._require_session(session_id)]
        if session.is_main:
            raise MuseGatewayError("主对话不支持该操作。")
        if action == "rename":
            session.title = title
        elif action in {"pin", "unpin"}:
            session.pinned = action == "pin"
        elif action in {"archive", "unarchive"}:
            session.archived = action == "archive"
        else:
            raise MuseGatewayError("无效的对话操作。")

    async def create_session(self, title: str = "") -> MuseSession:
        sid = f"mock-{uuid4().hex}"
        session = MuseSession(
            session_id=sid,
            title=title.strip() or "新对话",
            updated_at_ms=int(utc_now().timestamp() * 1000),
        )
        self._sessions[sid] = session
        self._histories[sid] = []
        return session.model_copy()

    async def get_history(
        self, session_id: str | None = None, limit: int = 20
    ) -> list[MuseMessage]:
        return await self.get_history_before(session_id, limit, before_seq=None)

    async def get_history_before(
        self, session_id: str | None, limit: int, *, before_seq: int | None
    ) -> list[MuseMessage]:
        history = self._histories[self._require_session(session_id)]
        if before_seq is not None:
            history = [msg for msg in history if msg.seq < before_seq]
        return [msg.model_copy(deep=True) for msg in history[-limit:]] if limit > 0 else []

    async def send_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MuseReply:
        sid = self._require_session(session_id)
        lock = self._send_locks.get(sid)
        if lock is None:
            lock = self._send_locks[sid] = asyncio.Lock()
        async with lock:
            previous = next(
                (msg.text for msg in reversed(self._histories[sid]) if msg.role == "user"), ""
            )
            prompts = [self._add_message(sid, "user", text, attachments=attachments)]
            self._turns[sid] = interjection_origin.get(), prompts
            try:
                commentary = "正在检索与整理结果…"
                bubble = self._add_message(sid, "assistant", commentary, is_commentary=True)
                if on_progress:
                    await on_progress(commentary)
                replies = []
                # Interjections append to prompts while the simulated work yields.
                for prompt in prompts:
                    replies.append(await self._answer(sid, prompt, previous))
                    previous = prompt.text
            finally:
                del self._turns[sid]

        return MuseReply(
            session_id=sid,
            text="\n\n".join(reply.text for reply in replies),
            messages=replies,
            attachments=[file for reply in replies for file in reply.attachments],
            choices=[choice for reply in replies for choice in reply.choices],
            commentaries=[commentary],
            commentary_messages=[bubble],
            last_seq=replies[-1].seq,
        ).model_copy(deep=True)

    async def interject(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
    ) -> bool:
        turn = self._turns.get(session_id or None)
        if turn is None or turn[0] != interjection_origin.get():
            return False
        turn[1].append(self._add_message(session_id or None, "user", text, attachments=attachments))
        return True

    async def _answer(
        self, sid: str | None, message: MuseMessage, previous: str
    ) -> MuseMessage:
        text = message.text
        attachments = message.attachments
        prompt = text.casefold()
        output: list[Attachment] = []
        lines = [
            f"我在「{self._sessions[sid].title}」中收到：{text.strip()}"
            if text.strip()
            else "我收到了你的附件。"
        ]
        if previous:
            lines.append(f"这次可以接着上条请求「{previous[:80]}」继续。")
        if attachments:
            names = "、".join(f"{item.filename}（{item.kind.value}）" for item in attachments)
            lines.append(f"共 {len(attachments)} 个附件：{names}。")
        if any(word in prompt for word in ("画", "图", "image", "draw")):
            image = await asyncio.to_thread(_preview_png)
            path = await asyncio.to_thread(
                _save_media, self.settings.media_dir, "mock-image.png", image
            )
            output.append(
                Attachment(
                    kind=AttachmentKind.IMAGE,
                    filename=path.name,
                    mime_type="image/png",
                    local_path=str(path),
                    url=f"/api/media/{path.name}",
                    size_bytes=len(image),
                )
            )
            lines.append("我生成了一张山景演示图，见附件。")
        choices: list[MuseChoiceGroup] = []
        if any(word in prompt for word in ("审批", "approve", "发邮件", "email")):
            approval = self.enqueue_approval("确认执行操作", text)
            self._approvals[approval.approval_id].session_id = sid
            lines.append("审批已提交，请在审批面板选择是否继续。")
        if any(word in prompt for word in ("选项", "widget", "核对", "choice")):
            choices.append(
                MuseChoiceGroup(
                    widget_id=f"widget-mock-{self._seq + 1}",
                    options=["是我本人操作的", "不是我操作的"],
                )
            )
            lines.append("请直接点击下方选项确认。")
        if len(lines) == 1:
            lines.append("我可以先列要点，再整理成一份可核对的行动清单。")
        return self._add_message(
            sid, role="assistant", text="\n\n".join(lines), attachments=output, choices=choices
        )

    def enqueue_proactive_message(
        self, text: str, *, choices: list[MuseChoiceGroup] | None = None
    ) -> MuseMessage:
        return self.inject_proactive_message(text, choices=choices)

    def inject_proactive_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        choices: list[MuseChoiceGroup] | None = None,
    ) -> MuseMessage:
        sid = self._require_session(session_id)
        return self._add_message(sid, role="assistant", text=text, choices=choices).model_copy(
            deep=True
        )

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return (await self.poll_session_events(None, after_seq, include_quoted=False)).messages

    async def poll_session_events(
        self,
        session_id: str | None,
        after_seq: int,
        *,
        include_quoted: bool = True,
    ) -> PollEventsResult:
        history = self._histories[self._require_session(session_id)]
        pending = [msg for msg in history if msg.seq > after_seq]
        return PollEventsResult(
            messages=[
                msg.model_copy(deep=True)
                for msg in pending
                if msg.role == "assistant" and not msg.is_commentary
            ],
            safe_cursor=max((msg.seq for msg in pending), default=after_seq),
        )

    def enqueue_approval(self, title: str, description: str) -> ApprovalRequest:
        approval = ApprovalRequest(
            approval_id=f"mock-approval-{uuid4().hex}",
            title=title,
            description=description,
            choices=[
                ApprovalChoice(id="approve", label="允许一次", style="primary"),
                ApprovalChoice(id="deny", label="拒绝", style="danger"),
            ],
        )
        self._approvals[approval.approval_id] = approval
        return approval.model_copy(deep=True)

    async def list_pending_approvals(self) -> list[ApprovalRequest]:
        return [
            ap.model_copy(deep=True) for ap in self._approvals.values() if ap.status == "pending"
        ]

    async def decide_approval(self, approval_id: str, decision: str) -> ApprovalRequest:
        approval = self._approvals.get(approval_id)
        if approval is None or approval.status != "pending":
            raise MuseGatewayError("该审批已结束或不存在。")
        decision = decision.strip().casefold()
        if decision in {"approve", "yes", "allow_once"}:
            approval.status = "approved"
        elif decision in {"deny", "no", "reject"}:
            approval.status = "denied"
        else:
            raise MuseGatewayError("请选择该审批提供的选项。")
        approval.decided_at = utc_now()
        return approval.model_copy(deep=True)

    async def get_overview_info(self) -> MuseOverviewInfo:
        return MuseOverviewInfo(
            vm_id=self._status.vm_id,
            identity=self._status.identity,
            session_count=len(self._sessions),
            unread_count=1,
            pending_approvals_count=len(await self.list_pending_approvals()),
            active_voice="Calm",
        )

    async def list_tasks(self) -> list[MuseTaskInfo]:
        now = utc_now().astimezone()
        next_briefing = now.replace(hour=8, minute=30, second=0, microsecond=0)
        if next_briefing <= now:
            next_briefing += timedelta(days=1)
        return [
            MuseTaskInfo(
                task_id="mock-morning-briefing",
                title="每日早报汇总",
                schedule="每天 08:30",
                next_run_at=next_briefing.isoformat(timespec="seconds"),
                last_status="succeeded",
            ),
            MuseTaskInfo(
                task_id="mock-weekly-report",
                title="周报整理提醒",
                schedule="每周五 18:00",
                enabled=False,
                paused=True,
            ),
        ]

    async def list_goals(self) -> list[MuseGoalInfo]:
        return [
            MuseGoalInfo(
                goal_id="mock-release-v02",
                title="完成 MuseConnect v0.2 发布",
                status="active",
                summary="已整理功能清单，正在验证信息查询和权限隔离。",
            ),
            MuseGoalInfo(
                goal_id="mock-weekly-review",
                title="每周技术复盘",
                status="active",
                summary="本周复盘聚焦消息路由和上游异常处理。",
            ),
        ]

    async def get_mail_info(self, limit: int = 10) -> MuseMailInfo:
        now = utc_now()
        threads = [
            MuseMailThreadInfo(
                thread_id="mock-mail-release",
                subject="v0.2 发布说明待核对",
                sender="release@example.com",
                snippet="请核对新增查询项、权限范围和模拟模式截图。",
                updated_at=(now - timedelta(minutes=25)).isoformat(timespec="seconds"),
                unread=True,
            ),
            MuseMailThreadInfo(
                thread_id="mock-mail-review",
                subject="本周技术复盘议程",
                sender="engineering@example.com",
                snippet="先看消息路由回归，再复盘邮件服务未开通时的处理。",
                updated_at=(now - timedelta(hours=3)).isoformat(timespec="seconds"),
            ),
        ]
        return MuseMailInfo(address=self._status.identity, threads=threads[:limit])

    async def list_connectors(self, *, connected_only: bool = True) -> list[MuseConnectorInfo]:
        connectors = [
            MuseConnectorInfo(
                connector_id="gmail", name="Gmail", state="connected", description="查找邮件及会话。"
            ),
            MuseConnectorInfo(
                connector_id="github", name="GitHub", state="connected", description="查询仓库和拉取请求。"
            ),
            MuseConnectorInfo(
                connector_id="google-calendar",
                name="Google Calendar",
                description="查询日程和会议。",
            ),
        ]
        return [item for item in connectors if not connected_only or item.state == "connected"]

    async def list_cloud_activity(self, limit: int = 10) -> list[MuseActivityInfo]:
        now = utc_now()
        rows = [
            ("briefing", "早报已整理", "completed", "汇总了今日待办和两条项目更新。", 15),
            ("research", "项目资料检索", "running", "正在比对竞品的搜索功能。", 40),
            ("review", "归档上周复盘笔记", "completed", "已按主题整理 3 条行动项。", 180),
        ]
        return [
            MuseActivityInfo(
                activity_id=f"mock-activity-{key}",
                title=title,
                status=status,
                detail=detail,
                created_at=(now - timedelta(minutes=minutes)).isoformat(timespec="seconds"),
            )
            for key, title, status, detail, minutes in rows[:limit]
        ]

    async def search_messages(
        self, query: str, *, session_id: str | None = None, limit: int = 10
    ) -> list[MuseSearchHit]:
        if not (keyword := query.strip().casefold()):
            return []
        histories = (
            [self._histories[self._require_session(session_id)]]
            if session_id is not None
            else self._histories.values()
        )
        matches = sorted(
            (msg for history in histories for msg in history if keyword in msg.text.casefold()),
            key=lambda msg: msg.seq,
            reverse=True,
        )
        return [
            MuseSearchHit(
                session_id=msg.session_id,
                session_title=self._sessions[msg.session_id].title,
                seq=msg.seq,
                role=msg.role,
                snippet=msg.text,
                created_at=msg.created_at.isoformat(timespec="seconds"),
            )
            for msg in matches[:limit]
        ]

    async def list_session_files(
        self, session_id: str | None = None, limit: int = 15
    ) -> list[MuseFileInfo]:
        files = [
            *reversed(self._uploaded_files),
            *(
                MuseFileInfo(
                    filename=file.filename,
                    kind=file.kind,
                    mime_type=file.mime_type,
                    source_ref=file.source_ref or "",
                    seq=msg.seq,
                    url=file.url,
                )
                for msg in reversed(self._histories[self._require_session(session_id)])
                for file in msg.attachments
            ),
        ]
        return files[:limit]

    async def upload_file(
        self,
        local_path: Path,
        filename: str,
        *,
        mime_type: str = "application/octet-stream",
    ) -> MuseFileInfo:
        if not local_path.is_file():
            raise MuseGatewayError("待上传的文件不存在。")
        name = (filename or local_path.name).replace("\\", "/").rsplit("/", 1)[-1] or local_path.name
        mime = (
            mime_type.partition(";")[0].strip().lower()
            if mime_type and mime_type != "application/octet-stream"
            else (mimetypes.guess_type(name)[0] or "application/octet-stream")
        )
        kind = {
            "image": AttachmentKind.IMAGE,
            "audio": AttachmentKind.AUDIO,
            "video": AttachmentKind.VIDEO,
        }.get(mime.partition("/")[0], AttachmentKind.FILE)
        url: str | None = None
        try:
            resolved = local_path.resolve()
            if resolved.parent == self.settings.media_dir.resolve():
                url = "/api/media/" + quote(resolved.name, safe="")
        except OSError:
            pass
        info = MuseFileInfo(
            filename=name,
            kind=kind,
            mime_type=mime,
            source_ref=f"sandbox://workspace/user/files/{name}",
            seq=0,
            url=url,
        )
        self._uploaded_files.append(info)
        return info
