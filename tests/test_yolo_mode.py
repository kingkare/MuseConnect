"""Tests for YOLO auto-approval mode and 6-channel default delayed-reply push."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.core.settings_manager import RuntimeSettingsManager
from muse_connect.models import (
    IM_CHANNELS,
    ApprovalChoice,
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    MuseMessage,
    OutboundMessage,
)
from muse_connect.muse.base import MuseGatewayError
from muse_connect.muse.mock import MockMuseGateway
from muse_connect.muse.watcher import MuseWatcher
from muse_connect.store import StateStore


class _FakeAdapter(ChannelAdapter):
    def __init__(self, channel: ChannelType) -> None:
        super().__init__()
        self.channel_type = channel
        self.sent: list[OutboundMessage] = []
        self.approvals: list[tuple[str, ApprovalRequest]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, message: OutboundMessage) -> str | None:
        self.sent.append(message)
        return f"msg-{len(self.sent)}"

    async def send_approval(
        self, chat_id: str, approval: ApprovalRequest, *, thread_id: str | None = None
    ) -> str | None:
        self.approvals.append((chat_id, approval))
        return f"ap-{len(self.approvals)}"

    def status(self) -> ChannelStatus:
        return ChannelStatus(channel=self.channel_type, enabled=True, connected=True, detail="ok")


def _settings(tmp_path: Path, **overrides) -> Settings:
    return Settings(
        _env_file=None,
        MUSE_CONNECT_DATA_DIR=tmp_path,
        MUSE_CONNECT_MOCK=True,
        DINGTALK_ENABLED=True,
        DINGTALK_ADMIN_USERS="dt-admin",
        DINGTALK_ALLOWED_USERS="dt-user",
        **overrides,
    )


def test_defaults_include_all_six_im_channels_and_yolo_off(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert settings.muse_yolo_mode is False
    assert settings.push_targets == [c.value for c in IM_CHANNELS]
    assert "dingtalk" in settings.push_targets


async def test_settings_manager_hot_reloads_yolo_mode(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    try:
        manager = RuntimeSettingsManager(settings)
        assert manager.to_view()["muse"]["yolo_mode"] is False
        view, changed = await manager.update(store, {"muse": {"yolo_mode": True}})
        assert changed == ["muse"]
        assert view["muse"]["yolo_mode"] is True
        assert settings.muse_yolo_mode is True
        with pytest.raises(ValueError, match="muse.yolo_mode"):
            await manager.update(store, {"muse": {"yolo_mode": "yes"}})
        view, changed = await manager.reset_to_env(store, section="muse")
        assert changed == ["muse"]
        assert view["muse"]["yolo_mode"] is False
        assert settings.muse_yolo_mode is False
    finally:
        await store.close()


async def test_yolo_mode_auto_approves_without_notifying_admins(tmp_path: Path) -> None:
    settings = _settings(tmp_path, MUSE_YOLO_MODE=True)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    dingtalk = _FakeAdapter(ChannelType.DINGTALK)
    channels.register(dingtalk)
    router = MessageRouter(settings, muse, store, channels)
    try:
        approval = muse.enqueue_approval(
            "Upload a file and create a public link",
            "Muse wants to upload test-excel.xlsx to Muse storage.",
        )
        await router.handle_approval_event(approval)
        assert await muse.list_pending_approvals() == []
        assert dingtalk.approvals == []
        activities = await store.list_activities(10)
        assert any(
            event.title == "YOLO 模式已自动批准"
            and event.metadata.get("approval_id") == approval.approval_id
            and event.metadata.get("yolo") is True
            for event in activities
        )
    finally:
        await muse.close()
        await store.close()


async def test_yolo_waits_for_confirmation_without_prompting_and_retries_after_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, MUSE_YOLO_MODE=True)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    dingtalk = _FakeAdapter(ChannelType.DINGTALK)
    channels.register(dingtalk)
    router = MessageRouter(settings, muse, store, channels)
    clock = 100.0
    monkeypatch.setattr("muse_connect.core.router.monotonic", lambda: clock)
    try:
        approval = ApprovalRequest(
            approval_id="ap-fail-1",
            title="Upload file",
            description="Upload test.xlsx",
            choices=[
                ApprovalChoice(id="allow_once", label="允许一次", style="primary"),
                ApprovalChoice(id="deny", label="拒绝", style="danger"),
            ],
        )
        decide = AsyncMock(
            side_effect=[
                MuseGatewayError("boom"),
                approval.model_copy(update={"status": "approved"}),
            ]
        )
        monkeypatch.setattr(muse, "decide_approval", decide)
        await router.handle_approval_event(approval)
        await router.handle_approval_event(approval)
        assert decide.await_count == 1 and not dingtalk.approvals
        activities = await store.list_activities(10)
        assert [event.metadata["code"] for event in activities] == ["YOLO_UNCONFIRMED"]
        clock += 3
        await router.handle_approval_event(approval)
        await router.handle_approval_event(approval)
        assert decide.await_count == 2 and not dingtalk.approvals
        assert (await store.list_activities(1))[0].metadata["code"] == "YOLO_APPROVED"
    finally:
        await muse.close()
        await store.close()


async def test_disabling_yolo_restores_manual_handling_for_unconfirmed_request(tmp_path):
    settings = _settings(tmp_path, MUSE_YOLO_MODE=True)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    channels = ChannelRegistry()
    dingtalk = _FakeAdapter(ChannelType.DINGTALK)
    channels.register(dingtalk)
    router = MessageRouter(settings, muse, store, channels)
    watcher = MuseWatcher(
        muse,
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
        is_yolo_enabled=lambda: settings.muse_yolo_mode,
    )
    try:
        await muse.connect()
        approval = muse.enqueue_approval("Review", "File")
        muse.decide_approval = AsyncMock(side_effect=TimeoutError())
        await watcher.poll_once()
        assert dingtalk.approvals == []
        settings.muse_yolo_mode = False
        await watcher.poll_once()
        await watcher.poll_once()
        muse.decide_approval.assert_awaited_once_with(approval.approval_id, "approve")
        assert dingtalk.approvals == [("dt-admin", approval)]
    finally:
        await muse.close()
        await store.close()


def test_yolo_prefers_once_preserves_scope_and_never_selects_deny():
    approval = ApprovalRequest(
        approval_id="ap",
        title="Review",
        choices=[
            ApprovalChoice(id="cancel", label="Cancel"),
            ApprovalChoice(id="deny@5", label="Deny", style="danger"),
        ],
    )
    assert MessageRouter._yolo_choice(approval) is None
    approval.choices.append(ApprovalChoice(id="allow_always:recipient@5", label="Allow recipient"))
    assert MessageRouter._yolo_choice(approval) == "allow_always:recipient@5"
    approval.choices.append(ApprovalChoice(id="allow_once@5", label="Allow once"))
    assert MessageRouter._yolo_choice(approval) == "allow_once@5"


async def test_enabling_yolo_auto_approves_already_pending_approval_on_next_poll(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, MUSE_YOLO_MODE=False)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    dingtalk = _FakeAdapter(ChannelType.DINGTALK)
    channels.register(dingtalk)
    router = MessageRouter(settings, muse, store, channels)
    watcher = MuseWatcher(
        muse,
        store,
        on_proactive_message=router.handle_proactive_message,
        on_approval=router.handle_approval_event,
        on_auth_error=router.handle_auth_error,
        is_yolo_enabled=lambda: settings.muse_yolo_mode,
    )
    try:
        await watcher.poll_once()
        muse.enqueue_approval("Upload a file", "test-excel.xlsx")
        await watcher.poll_once()
        # First poll with YOLO off notifies admin once.
        assert len(dingtalk.approvals) == 1
        assert len(await muse.list_pending_approvals()) == 1

        # Turning YOLO on immediately resolves the already-pending approval on the next poll.
        settings.muse_yolo_mode = True
        await watcher.poll_once()
        assert await muse.list_pending_approvals() == []
        assert len(dingtalk.approvals) == 1
    finally:
        await muse.close()
        await store.close()


async def test_yolo_admin_command_toggles_and_persists(tmp_path: Path) -> None:
    settings = _settings(tmp_path, MUSE_YOLO_MODE=False)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    dingtalk = _FakeAdapter(ChannelType.DINGTALK)
    channels.register(dingtalk)
    manager = RuntimeSettingsManager(settings)
    woken = False

    def wake() -> None:
        nonlocal woken
        woken = True

    router = MessageRouter(
        settings, muse, store, channels, settings_manager=manager, wake_watcher=wake
    )
    try:
        # Non-admin denied.
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.DINGTALK,
                chat_id="dt-user",
                user_id="dt-user",
                scope=ChatScope.PRIVATE,
                text="/yolo on",
            )
        )
        assert settings.muse_yolo_mode is False
        assert "仅供管理员" in dingtalk.sent[-1].text

        # Admin turns YOLO on.
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.DINGTALK,
                chat_id="dt-admin",
                user_id="dt-admin",
                scope=ChatScope.PRIVATE,
                text="/yolo on",
            )
        )
        assert settings.muse_yolo_mode is True
        assert woken is True
        assert "已开启" in dingtalk.sent[-1].text

        # Admin checks status and turns it off.
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.DINGTALK,
                chat_id="dt-admin",
                user_id="dt-admin",
                scope=ChatScope.PRIVATE,
                text="/yolo status",
            )
        )
        assert "已开启" in dingtalk.sent[-1].text
        await router.handle_inbound(
            InboundMessage(
                channel=ChannelType.DINGTALK,
                chat_id="dt-admin",
                user_id="dt-admin",
                scope=ChatScope.PRIVATE,
                text="/yolo off",
            )
        )
        assert settings.muse_yolo_mode is False
        assert "已关闭" in dingtalk.sent[-1].text
    finally:
        await muse.close()
        await store.close()


async def test_default_push_targets_deliver_delayed_dingtalk_followup_and_file(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = StateStore(tmp_path / "state.db")
    await store.initialize()
    muse = MockMuseGateway(settings)
    await muse.connect()
    channels = ChannelRegistry()
    dingtalk = _FakeAdapter(ChannelType.DINGTALK)
    channels.register(dingtalk)
    router = MessageRouter(settings, muse, store, channels)
    try:
        xlsx = tmp_path / "test-excel.xlsx"
        xlsx.write_bytes(b"PK\x03\x04dummy-xlsx")
        delayed = MuseMessage(
            seq=42,
            role="assistant",
            text="做好了，一个简单的测试 Excel。",
            attachments=[
                Attachment(
                    kind=AttachmentKind.FILE,
                    filename="test-excel.xlsx",
                    mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    local_path=str(xlsx),
                )
            ],
        )
        await router.handle_proactive_message(delayed)
        assert len(dingtalk.sent) == 1
        assert dingtalk.sent[0].chat_id == "dt-admin"
        assert "测试 Excel" in dingtalk.sent[0].text
        assert len(dingtalk.sent[0].attachments) == 1
        assert dingtalk.sent[0].attachments[0].filename == "test-excel.xlsx"
    finally:
        await muse.close()
        await store.close()
