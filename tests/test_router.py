from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from muse_connect.channels.base import ChannelAdapter, ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core.router import MessageRouter
from muse_connect.media.tts import TTSClient
from muse_connect.models import (
    ApprovalRequest,
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    ChatScope,
    GatewayStatus,
    InboundMessage,
    MuseMessage,
    MuseReply,
    MuseSession,
    OutboundMessage,
    VoiceMode,
)
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError, ProgressCallback
from muse_connect.proxy import ProxyManager
from muse_connect.store import StateStore


def isolated_settings(path: Path, **overrides: Any) -> Settings:
    defaults = {
        "MUSE_CONNECT_DATA_DIR": path,
        "MUSE_CONNECT_MOCK": True,
        "MUSE_COOKIE": "",
        "PROXY_ENABLED": None,
        "PROXY_ONLY": False,
        "HTTP_PROXY": "",
        "HTTPS_PROXY": "",
        "MUSE_PROXY": "",
        "TELEGRAM_PROXY": "",
        "STT_PROXY": "",
        "TTS_PROXY": "",
        "ONEBOT_MEDIA_PROXY": "",
        "NO_PROXY": "localhost,127.0.0.1,::1,host.docker.internal",
        "ADMIN_TOKEN": "",
        "ONEBOT_ENABLED": False,
        "TELEGRAM_ENABLED": False,
        "TTS_DEFAULT_MODE": "auto",
        "QQ_ADMIN_USERS": "10,11",
        "QQ_ALLOWED_USERS": "12",
        "QQ_ALLOWED_GROUPS": "100",
        "TELEGRAM_ADMIN_USERS": "20",
        "TELEGRAM_ALLOWED_USERS": "21",
        "TELEGRAM_ALLOWED_GROUPS": "-100",
        "PROACTIVE_PUSH_TARGETS": "qq",
        "STT_MODEL": "whisper-1",
        "TTS_VOICE": "zh-CN-XiaoxiaoNeural",
    }
    return Settings(_env_file=None, **(defaults | overrides))


class FakeMuse(MuseClient):
    def __init__(self) -> None:
        self.status_value = GatewayStatus(
            connected=True, authenticated=True, mock_mode=True, cookie_present=True, vm_id="vm-demo"
        )
        self.sessions = [
            MuseSession(is_main=True, pinned=True),
            MuseSession(session_id="side-a", title="项目甲"),
            MuseSession(session_id="side-b", title="项目乙"),
        ]
        self.new_titles: list[str] = []
        self.sends: list[tuple[str, str | None, list[Attachment]]] = []
        self.histories: dict[str | None, list[MuseMessage]] = {}
        self.history_queries: list[tuple[str | None, int]] = []
        self.approvals: dict[str, ApprovalRequest] = {}
        self.decisions: list[tuple[str, str]] = []
        self.reply_text = "这是 Muse 的回复。"
        self.reply_attachments: list[Attachment] = []
        self.error: MuseError | None = None
        self.next_seq = 10
        self.cookies: list[str] = []

    async def connect(self) -> GatewayStatus:
        return self.status_value

    async def close(self) -> None:
        pass

    async def get_status(self, refresh: bool = False) -> GatewayStatus:
        return self.status_value

    async def update_cookie(self, raw_cookie: str) -> GatewayStatus:
        if raw_cookie == "expired":
            raise MuseAuthError("expired Cookie")
        self.cookies.append(raw_cookie)
        return self.status_value

    async def list_sessions(self) -> list[MuseSession]:
        return list(self.sessions)

    async def create_session(self, title: str = "") -> MuseSession:
        await asyncio.sleep(0)
        self.new_titles.append(title)
        session = MuseSession(session_id=f"created-{len(self.new_titles)}", title=title or "新对话")
        self.sessions.append(session)
        return session

    async def get_history(
        self, session_id: str | None = None, limit: int = 20
    ) -> list[MuseMessage]:
        self.history_queries.append((session_id, limit))
        return self.histories.get(session_id, [])[-limit:]

    async def send_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MuseReply:
        self.sends.append((text, session_id, attachments or []))
        if self.error:
            raise self.error
        seq = self.next_seq
        self.next_seq += 10
        messages = [
            MuseMessage(
                seq=seq,
                session_id=session_id,
                role="user",
                text=text,
                attachments=attachments or [],
            ),
            MuseMessage(
                seq=seq + 1, session_id=session_id, is_commentary=True, text="正在查找资料"
            ),
            MuseMessage(
                seq=seq + 3,
                session_id=session_id,
                text=self.reply_text,
                attachments=self.reply_attachments,
            ),
        ]
        self.histories.setdefault(session_id, []).extend(messages)
        if on_progress:
            await on_progress("正在查找资料")
            await on_progress("马上完成")
        return MuseReply(
            session_id=session_id,
            text=self.reply_text,
            messages=messages,
            attachments=self.reply_attachments,
            commentaries=["正在查找资料"],
            last_seq=seq + 4,
        )

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        return [
            m for m in self.histories.get(None, []) if m.role == "assistant" and m.seq > after_seq
        ]

    async def list_pending_approvals(self) -> list[ApprovalRequest]:
        return [a for a in self.approvals.values() if a.status == "pending"]

    async def decide_approval(self, approval_id: str, decision: str) -> ApprovalRequest:
        self.decisions.append((approval_id, decision))
        approval = self.approvals[approval_id]
        approval.status = "denied" if decision == "deny" else "approved"
        return approval

    def enqueue_proactive_message(self, text: str) -> MuseMessage:
        self.next_seq += 1
        message = MuseMessage(seq=self.next_seq, text=text)
        self.histories.setdefault(None, []).append(message)
        return message

    def enqueue_approval(self, title: str, description: str) -> ApprovalRequest:
        approval = ApprovalRequest(
            approval_id=f"approval-{len(self.approvals) + 1}", title=title, description=description
        )
        self.approvals[approval.approval_id] = approval
        return approval


class FakeChannel(ChannelAdapter):
    def __init__(self, channel_type: ChannelType) -> None:
        super().__init__()
        self.channel_type = channel_type
        self.connected = True
        self.edit_success = True
        self.sent: list[OutboundMessage] = []
        self.typing: list[tuple[str, ChatScope]] = []
        self.progress: list[tuple[str, str, ChatScope, str | None]] = []
        self.edits: list[tuple[str, str, str, ChatScope]] = []
        self.deleted: list[tuple[str, str]] = []
        self.prompts: list[tuple[str, str, ChatScope]] = []

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    def status(self) -> ChannelStatus:
        return ChannelStatus(
            channel=self.channel_type, enabled=True, connected=self.connected, detail="Ready"
        )

    async def send(self, message: OutboundMessage) -> str:
        self.sent.append(message)
        return "outbound"

    async def send_typing(
        self, chat_id: str, scope: ChatScope = ChatScope.PRIVATE, *, thread_id: str | None = None
    ) -> None:
        self.typing.append((chat_id, scope))

    async def send_progress(
        self,
        chat_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        self.progress.append((chat_id, text, scope, reply_to_message_id))
        return "progress"

    async def edit_progress(
        self, chat_id: str, message_id: str, text: str, *, scope: ChatScope = ChatScope.PRIVATE
    ) -> bool:
        self.edits.append((chat_id, message_id, text, scope))
        return self.edit_success

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        self.deleted.append((chat_id, message_id))
        return True

    async def send_approval(
        self,
        chat_id: str,
        approval: ApprovalRequest,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        thread_id: str | None = None,
    ) -> str:
        self.prompts.append((chat_id, approval.approval_id, scope))
        return "approval"


class FakeSTT:
    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        self.settings = settings
        self.proxy_manager = proxy_manager
        self.calls: list[Path] = []
        self.fail = False
        self.configured = True

    def is_configured(self) -> bool:
        return self.configured

    async def transcribe(self, audio_path: Path) -> str:
        self.calls.append(audio_path)
        if self.fail:
            raise RuntimeError("STT unavailable")
        return "语音内容"


class FakeTTS:
    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        self.settings = settings
        self.proxy_manager = proxy_manager
        self.calls: list[tuple[str, Path, str]] = []
        self.fail = False

    async def synthesize(
        self, text: str, output_dir: Path, *, voice: str | None = None, fmt: str = "mp3"
    ) -> Path:
        self.calls.append((text, output_dir, fmt))
        if self.fail:
            raise RuntimeError("TTS unavailable")
        path = output_dir / f"utterance.{fmt}"
        path.write_bytes(b"stub-audio")
        return path


@dataclass
class Harness:
    settings: Settings
    store: StateStore
    muse: FakeMuse
    router: MessageRouter
    qq: FakeChannel
    telegram: FakeChannel


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncIterator[Harness]:
    settings = isolated_settings(tmp_path)
    settings.ensure_dirs()
    store = StateStore(settings.db_path)
    await store.initialize()
    muse = FakeMuse()
    registry = ChannelRegistry()
    qq, telegram = FakeChannel(ChannelType.QQ), FakeChannel(ChannelType.TELEGRAM)
    for adapter in (qq, telegram):
        registry.register(adapter)
    try:
        yield Harness(
            settings, store, muse, MessageRouter(settings, muse, store, registry), qq, telegram
        )
    finally:
        await store.close()


def inbound(text: str, **overrides: Any) -> InboundMessage:
    defaults = dict(
        text=text, channel=ChannelType.QQ, user_id="10", chat_id="10", message_id="inbound"
    )
    return InboundMessage(**(defaults | overrides))


async def handled(store: StateStore) -> dict[str, str]:
    async with store.conn.execute("SELECT event_key, origin_channel FROM handled_events") as cursor:
        return {row["event_key"]: row["origin_channel"] for row in await cursor.fetchall()}


async def test_admin_relay_edits_progress_and_attributes_every_assistant_seq(
    harness: Harness,
) -> None:
    await harness.router.handle_inbound(inbound("你好"))
    assert harness.muse.sends == [("你好", None, [])]
    binding = await harness.store.get_binding("qq:private:10")
    assert binding is not None and binding.muse_session_id is None
    assert harness.qq.typing == [("10", ChatScope.PRIVATE)]
    assert harness.qq.progress == [("10", "Muse 正在思考…", ChatScope.PRIVATE, "inbound")]
    assert [edit[2] for edit in harness.qq.edits] == [
        "Muse 正在思考…\n正在查找资料",
        harness.muse.reply_text,
    ]
    assert not harness.qq.deleted and not harness.qq.sent
    assert await handled(harness.store) == {f"main:seq:{seq}": "qq" for seq in (11, 13, 14)}
    events = await harness.store.list_activities()
    assert (events[-1].kind, events[-1].channel, events[-1].level) == ("message", "qq", "success")


async def test_extra_users_get_persistent_isolated_side_chats(harness: Harness) -> None:
    qq = inbound("第一次", chat_id="12", user_id="12")
    tg = inbound("另一个用户", channel=ChannelType.TELEGRAM, chat_id="21", user_id="21")
    await harness.router.handle_inbound(qq)
    await harness.router.handle_inbound(tg)
    restarted = MessageRouter(
        harness.settings, harness.muse, harness.store, harness.router.channels
    )
    await restarted.handle_inbound(qq.model_copy(update={"text": "继续"}))
    assert [call[1] for call in harness.muse.sends] == ["created-1", "created-2", "created-1"]
    assert len(await harness.store.list_bindings()) == 2
    keys = await handled(harness.store)
    assert keys and all(key.startswith("session:") for key in keys)


async def test_former_admin_cannot_relay_to_a_previously_opened_session(harness: Harness) -> None:
    await harness.router.handle_inbound(inbound("/open side-a"))
    harness.settings.qq_admin_users = "11"
    harness.settings.qq_allowed_users = "10,12"
    restarted = MessageRouter(
        harness.settings, harness.muse, harness.store, harness.router.channels
    )
    await restarted.handle_inbound(inbound("发送到自己的会话"))
    assert harness.muse.sends[-1][1] == "created-1"


async def test_group_requires_mention_or_command_and_shares_only_its_own_side_chat(
    harness: Harness,
) -> None:
    group = inbound("日常闲聊", scope=ChatScope.GROUP, chat_id="100", user_id="someone")
    await harness.router.handle_inbound(group)
    assert not harness.muse.sends and not harness.muse.new_titles and not harness.qq.sent
    await harness.router.handle_inbound(group.model_copy(update={"text": "/help@DemoBot"}))
    assert "当前会话：qq 群聊 100" in harness.qq.sent[0].text
    assert harness.qq.sent[0].scope == ChatScope.GROUP
    await asyncio.gather(
        *(
            harness.router.handle_inbound(
                group.model_copy(update={"user_id": uid, "mentioned_bot": True})
            )
            for uid in ("10", "12", "someone")
        )
    )
    assert [call[1] for call in harness.muse.sends] == ["created-1"] * 3
    assert len(harness.muse.new_titles) == 1
    assert (await harness.store.list_activities())[0].level == "warn"


async def test_parallel_first_group_messages_create_one_binding(harness: Harness) -> None:
    group = inbound("任务", scope=ChatScope.GROUP, chat_id="100", mentioned_bot=True)
    await asyncio.gather(harness.router.handle_inbound(group), harness.router.handle_inbound(group))
    assert harness.muse.new_titles == ["qq 群聊 100"]
    assert [call[1] for call in harness.muse.sends] == ["created-1", "created-1"]


@pytest.mark.parametrize(
    "message",
    [
        inbound("/help", user_id="999", chat_id="999"),
        inbound("/status", scope=ChatScope.GROUP, chat_id="unexpected-group"),
        inbound(
            "@机器人",
            channel=ChannelType.TELEGRAM,
            scope=ChatScope.GROUP,
            chat_id="99",
            mentioned_bot=True,
        ),
    ],
)
async def test_unauthorized_messages_are_silent_and_audited(
    harness: Harness, message: InboundMessage
) -> None:
    await harness.router.handle_inbound(message)
    assert not harness.qq.sent and not harness.telegram.sent and not harness.muse.sends
    assert await harness.store.list_bindings() == []
    events = await harness.store.list_activities()
    assert len(events) == 1 and events[0].level == "warn"


@pytest.mark.parametrize(
    "command", ["/main", "/chats", "/thread 2", "/open side-a", "/status", "/approve a yes"]
)
async def test_non_admin_is_denied_privileged_commands(harness: Harness, command: str) -> None:
    await harness.router.handle_inbound(inbound(command, user_id="12", chat_id="12"))
    assert "管理员" in harness.qq.sent[-1].text
    assert not harness.muse.new_titles and not harness.muse.sends and not harness.muse.decisions


@pytest.mark.parametrize("command", ["/main", "/chats", "/thread 1", "/open side-a"])
async def test_group_administrators_cannot_switch_to_other_chats(
    harness: Harness, command: str
) -> None:
    await harness.router.handle_inbound(
        inbound("/new 独立会话", chat_id="100", scope=ChatScope.GROUP)
    )
    await harness.router.handle_inbound(inbound(command, chat_id="100", scope=ChatScope.GROUP))
    assert "私聊" in harness.qq.sent[-1].text
    bindings = await harness.store.list_bindings()
    assert len(bindings) == 1 and bindings[0].muse_session_id == "created-1"


async def test_console_archive_keeps_chat_numbers_stable_and_rejects_old_selection(
    harness: Harness,
) -> None:
    await harness.router.handle_inbound(inbound("/chats"))
    archived = MuseSession(session_id="side-a", title="项目甲", archived=True)
    await harness.router.sync_console_session(archived)
    await harness.router.handle_inbound(inbound("/thread 2"))
    assert "未找到" in harness.qq.sent[-1].text
    await harness.router.handle_inbound(inbound("/thread 3"))
    assert "项目乙" in harness.qq.sent[-1].text
    await harness.router.sync_console_session(MuseSession(session_id="side-a", title="恢复的项目"))
    await harness.router.handle_inbound(inbound("/thread 2"))
    assert "恢复的项目" in harness.qq.sent[-1].text


async def test_admin_session_commands_follow_shown_order_and_preserve_voice(
    harness: Harness,
) -> None:
    async def command(text: str) -> None:
        await harness.router.handle_inbound(inbound(text))

    harness.settings.tts_default_mode = VoiceMode.OFF
    await command("/voice")
    assert harness.qq.sent[-1].text == "语音模式：off"
    await command("/voice on")
    await command("/voice maybe")
    assert "用法" in harness.qq.sent[-1].text
    await command("/chats")
    assert "1. Main Chat" in harness.qq.sent[-1].text and "2. 项目甲" in harness.qq.sent[-1].text
    harness.muse.sessions.reverse()
    await command("/thread 2")
    assert "项目甲" in harness.qq.sent[-1].text
    await command("/open side-b")
    assert "项目乙" in harness.qq.sent[-1].text
    await command("/open missing")
    assert "未找到" in harness.qq.sent[-1].text
    await command("/new 私人 会话")
    assert harness.muse.new_titles == ["私人 会话"]
    await command("/help")
    assert "私人 会话" in harness.qq.sent[-1].text and "语音模式：on" in harness.qq.sent[-1].text
    await command("/main")
    binding = await harness.store.get_binding("qq:private:10")
    assert (
        binding is not None
        and binding.muse_session_id is None
        and binding.voice_mode == VoiceMode.ON
    )
    await command("/status")
    for detail in ("vm-demo", "已验证", "qq", "telegram", "STT", "TTS"):
        assert detail in harness.qq.sent[-1].text


@pytest.mark.parametrize(
    ("choice", "normalized"),
    [
        ("yes", "approve"),
        ("y", "approve"),
        ("同意", "approve"),
        ("no", "deny"),
        ("n", "deny"),
        ("拒绝", "deny"),
        ("Allow-Once", "Allow-Once"),
    ],
)
async def test_admin_decides_approval_and_records_result(
    harness: Harness, choice: str, normalized: str
) -> None:
    approval = harness.muse.enqueue_approval("发布申请", "请确认")
    await harness.router.handle_inbound(inbound(f"/approve {approval.approval_id} {choice}"))
    assert harness.muse.decisions == [(approval.approval_id, normalized)]
    assert ("已拒绝" if normalized == "deny" else "已同意") in harness.qq.sent[-1].text
    assert (await harness.store.list_activities())[-1].kind == "approval"


@pytest.mark.parametrize(
    ("channel", "mode", "voice_flag", "expected_fmt"),
    [
        (ChannelType.TELEGRAM, VoiceMode.AUTO, True, "ogg"),
        (ChannelType.QQ, VoiceMode.ON, False, "mp3"),
        (ChannelType.QQ, VoiceMode.OFF, True, None),
        (ChannelType.QQ, VoiceMode.AUTO, False, None),
    ],
)
async def test_voice_transcription_and_reply_format(
    harness: Harness,
    channel: ChannelType,
    mode: VoiceMode,
    voice_flag: bool,
    expected_fmt: str | None,
) -> None:
    harness.settings.tts_default_mode = mode
    stt, tts = FakeSTT(harness.settings), FakeTTS(harness.settings)
    harness.router.stt, harness.router.tts = stt, tts
    audio = harness.settings.media_dir / "incoming.wav"
    audio.write_bytes(b"stub-audio")
    file = Attachment(kind=AttachmentKind.FILE, filename="补充资料.pdf")
    voice = Attachment(
        kind=AttachmentKind.VOICE if voice_flag else AttachmentKind.AUDIO, local_path=str(audio)
    )
    user_id, adapter = (
        ("20", harness.telegram) if channel == ChannelType.TELEGRAM else ("10", harness.qq)
    )
    await harness.router.handle_inbound(
        inbound(
            "请记录",
            user_id=user_id,
            chat_id=user_id,
            channel=channel,
            attachments=[voice, file],
            is_voice_input=voice_flag,
        )
    )
    assert stt.calls == [audio]
    assert harness.muse.sends == [("请记录\n[语音转写] 语音内容", None, [file])]
    if expected_fmt:
        assert tts.calls == [(harness.muse.reply_text, harness.settings.media_dir, expected_fmt)]
        assert adapter.deleted == [(user_id, "progress")]
        attachment = adapter.sent[-1].attachments[0]
        assert attachment.kind == AttachmentKind.VOICE
        assert attachment.local_path is not None and Path(attachment.local_path).is_file()
    else:
        assert not tts.calls
        assert adapter.edits[-1][2] == harness.muse.reply_text


async def test_stt_setup_error_and_tts_failure_give_usable_feedback(harness: Harness) -> None:
    audio = Attachment(
        kind=AttachmentKind.AUDIO, local_path=str(harness.settings.media_dir / "test.wav")
    )
    message = inbound("", is_voice_input=True, attachments=[audio])
    await harness.router.handle_inbound(message)
    assert (
        "STT_API_BASE_URL" in harness.qq.sent[-1].text and "STT_API_KEY" in harness.qq.sent[-1].text
    )
    assert not harness.muse.sends
    stt, tts = FakeSTT(harness.settings), FakeTTS(harness.settings)
    harness.router.stt, harness.router.tts = stt, tts
    stt.fail = True
    await harness.router.handle_inbound(message)
    assert "语音转写失败" in harness.qq.sent[-1].text and not harness.muse.sends
    stt.fail, tts.fail = False, True
    await harness.router.handle_inbound(message)
    assert harness.qq.edits[-1][2] == harness.muse.reply_text
    assert any(event.title == "语音合成失败" for event in await harness.store.list_activities())


@pytest.mark.parametrize(
    ("status", "level", "title"),
    [
        (401, "error", "TTS 密钥无效或已失效"),
        (429, "warn", "语音合成失败"),
    ],
)
async def test_tts_provider_failure_records_console_event_and_auth_failure_alert(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, status: int, level: str, title: str
) -> None:
    settings = harness.settings
    settings.tts_provider = "cartesia"
    settings.tts_api_key = key = "router-cartesia-test-key"
    settings.tts_voice = "cartesia-voice"
    settings.tts_default_mode = VoiceMode.ON
    proxy = ProxyManager(settings)

    def respond(request):
        assert request.headers["Authorization"] == f"Bearer {key}"
        return httpx.Response(status, json={"error": key})

    client_kwargs = proxy.httpx_client_kwargs
    monkeypatch.setattr(
        proxy,
        "httpx_client_kwargs",
        lambda scope, **kwargs: (
            client_kwargs(scope, **kwargs) | {"transport": httpx.MockTransport(respond)}
        ),
    )
    harness.router.tts = TTSClient(settings, proxy_manager=proxy)
    react = AsyncMock()
    monkeypatch.setattr(harness.telegram, "set_reaction", react)
    queue = harness.store.subscribe_activities()
    try:
        await harness.router.handle_inbound(
            inbound("请语音回复", channel=ChannelType.TELEGRAM, chat_id="20", user_id="20")
        )
        (event,) = [e for e in await harness.store.list_activities() if e.kind == "media"]
        live_events = [queue.get_nowait() for _ in range(queue.qsize())]
        assert event in live_events
    finally:
        harness.store.unsubscribe_activities(queue)
    assert (event.level, event.title, event.channel) == (level, title, "telegram")
    assert event.metadata == {"provider": "cartesia", "status_code": status}
    assert f"HTTP {status}" in event.detail and key not in event.detail
    reply = harness.telegram.edits[-1][2]
    if status == 401:
        assert reply == f"{harness.muse.reply_text}\n\n语音合成：{event.detail}"
        assert react.await_args.args[2] == "😢"
    else:
        assert reply == harness.muse.reply_text
        assert react.await_args.args[2] == "👍"
    assert not harness.telegram.sent

    await harness.router.handle_inbound(inbound("/status"))
    assert "TTS：cartesia · cartesia-voice" in harness.qq.sent[-1].text


@pytest.mark.parametrize("with_media", [True, False])
async def test_long_reply_falls_back_to_chunks_with_media_grouped_once(
    harness: Harness, with_media: bool
) -> None:
    harness.qq.edit_success = with_media
    harness.muse.reply_text = "文" * 6000
    image = Attachment(kind=AttachmentKind.IMAGE, filename="图.png")
    harness.muse.reply_attachments = [image] if with_media else []
    await harness.router.handle_inbound(inbound("发送长文"))
    assert harness.qq.deleted == [("10", "progress")]
    assert [len(item.text) for item in harness.qq.sent] == [2800, 2800, 400]
    assert [item.attachments for item in harness.qq.sent] == [[image] if with_media else [], [], []]
    assert all(item.reply_to_message_id == "inbound" for item in harness.qq.sent)


@pytest.mark.parametrize("edit_success", [True, False])
async def test_split_reply_reuses_or_removes_the_placeholder_then_sends_each_bubble(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, edit_success: bool
) -> None:
    harness.qq.split_assistant_messages = True
    harness.qq.edit_success = edit_success
    image = Attachment(kind=AttachmentKind.IMAGE, filename="图.png")
    document = Attachment(kind=AttachmentKind.FILE, filename="引用.pdf")
    commentary = MuseMessage(seq=13, text="过程说明", is_commentary=True)
    answer = MuseMessage(seq=14, text="甲" * 3000, attachments=[image])
    file_bubble = MuseMessage(seq=15, attachments=[document])
    final = MuseMessage(seq=16, text="结论")
    send = AsyncMock(
        return_value=MuseReply(
            text=f"{answer.text}\n\n{final.text}",
            messages=[answer, file_bubble, final],
            commentary_messages=[commentary],
            commentaries=["流式临时稿", commentary.text],
            attachments=[image, document],
            last_seq=16,
        )
    )
    monkeypatch.setattr(harness.muse, "send_message", send)

    await harness.router.handle_inbound(inbound("拆分回复"))

    assert len(harness.qq.progress) == 1
    assert [item[2] for item in harness.qq.edits] == ["过程说明"]
    assert harness.qq.deleted == ([] if edit_success else [("10", "progress")])
    prefix = [] if edit_success else [("过程说明", [])]
    assert [(item.text, item.attachments) for item in harness.qq.sent] == [
        *prefix,
        ("甲" * 2800, [image]),
        ("甲" * 200, []),
        ("", [document]),
        ("结论", []),
    ]
    assert all(item.reply_to_message_id == "inbound" for item in harness.qq.sent)


async def test_push_respects_targets_but_approvals_and_auth_alert_all_online_admins(
    harness: Harness,
) -> None:
    await harness.router.handle_proactive_message(MuseMessage(seq=33, text="定时提醒"))
    assert [(item.chat_id, item.text) for item in harness.qq.sent] == [
        ("10", "定时提醒"),
        ("11", "定时提醒"),
    ]
    assert not harness.telegram.sent
    approval = harness.muse.enqueue_approval("需要确认", "操作说明")
    await harness.router.handle_approval_event(approval)
    assert [chat_id for chat_id, _, _ in harness.qq.prompts] == ["10", "11"]
    assert harness.telegram.prompts == [("20", approval.approval_id, ChatScope.PRIVATE)]
    harness.muse.error = MuseAuthError("expired cookie")
    await harness.router.handle_inbound(inbound("正常消息"))
    assert harness.qq.deleted == [("10", "progress")]
    assert "Web 控制台" in harness.qq.sent[-1].text
    assert "Cookie" in harness.telegram.sent[-1].text
    assert [(event.kind, event.level) for event in await harness.store.list_activities()] == [
        ("push", "info"),
        ("approval", "info"),
        ("auth", "error"),
    ]
    harness.qq.connected = False
    await harness.router.handle_proactive_message(MuseMessage(text="频道离线时的提醒"))
    assert harness.qq.sent[-1].text != "频道离线时的提醒"


@pytest.mark.parametrize("origin", ["web", "qq"])
async def test_in_flight_main_reply_is_hidden_from_watcher_until_sequences_are_marked(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    ready, finish = asyncio.Event(), asyncio.Event()
    send = harness.muse.send_message

    async def paused(*args: Any, **kwargs: Any) -> MuseReply:
        reply = await send(*args, **kwargs)
        ready.set()
        await finish.wait()
        return reply

    monkeypatch.setattr(harness.muse, "send_message", paused)
    sending = (
        harness.router.send_from_web("主对话")
        if origin == "web"
        else harness.router.handle_inbound(inbound("主对话"))
    )
    task = asyncio.create_task(sending)
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        assert await harness.muse.poll_main_events(0)
        assert await harness.router.poll_main_for_watcher(0) == []
        if origin == "qq":
            approval = harness.muse.enqueue_approval("主对话等待审批", "请确认")
            await asyncio.wait_for(
                harness.router.handle_inbound(inbound(f"/approve {approval.approval_id} yes")),
                timeout=2,
            )
            assert harness.muse.decisions == [(approval.approval_id, "approve")]
            assert not task.done()
    finally:
        finish.set()
        await task
    assert await handled(harness.store) == {f"main:seq:{seq}": origin for seq in (11, 13, 14)}
    for message in await harness.router.poll_main_for_watcher(0):
        assert await harness.store.is_event_handled(f"main:seq:{message.seq}")
