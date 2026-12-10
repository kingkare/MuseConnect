from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta
from functools import partial
from importlib import import_module, metadata
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from muse_connect import __version__, main
from muse_connect.config import Settings
from muse_connect.core.settings_manager import SECRET_MASK, SETTINGS_KV_KEY, RuntimeSettingsManager
from muse_connect.media import tts
from muse_connect.models import IM_CHANNELS, ChannelType, GatewayStatus, utc_now
from muse_connect.proxy import ProxyConfig, ProxyManager, ProxyUpdateRequest
from muse_connect.store import StateStore
from muse_connect.web.app import AppContext, create_app
from tests.test_router import FakeChannel, FakeMuse, isolated_settings
from tests.test_web import make_context

_TOKEN = "v05-admin-fixture"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_STT_KEY = "env-stt-test-key"
_TTS_KEY = "env-tts-test-key"
_FEISHU_SECRET = "env-feishu-test-secret"
_ADAPTER_IMPORTS = {
    ChannelType.QQ: ("onebot_v11", "OneBotV11Adapter"),
    ChannelType.QQ_BOT: ("qq_bot", "QQBotAdapter"),
    ChannelType.TELEGRAM: ("telegram", "TelegramAdapter"),
    ChannelType.FEISHU: ("feishu", "FeishuAdapter"),
    ChannelType.DINGTALK: ("dingtalk", "DingTalkAdapter"),
    ChannelType.DISCORD: ("discord", "DiscordAdapter"),
}


def runtime_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "ADMIN_TOKEN": _TOKEN,
        "QQ_BOT_ENABLED": False,
        "FEISHU_ENABLED": False,
        "FEISHU_APP_SECRET": _FEISHU_SECRET,
        "FEISHU_MODE": "long_connection",
        "DINGTALK_ENABLED": False,
        "DISCORD_ENABLED": False,
        "STT_API_BASE_URL": "",
        "STT_API_KEY": _STT_KEY,
        "TTS_API_KEY": _TTS_KEY,
        "MUSE_WATCH_INTERVAL_SEC": 2.5,
        "ACP_ENABLED": True,
        "ACP_APPROVAL_MODE": "ask",
        "UPDATE_CHECK_REPO": "znc15/MuseConnect",
    }
    return isolated_settings(tmp_path, **(defaults | overrides))


class RecordingAdapter(FakeChannel):
    def __init__(
        self, channel: ChannelType, settings: Settings, *, proxy_manager: ProxyManager
    ) -> None:
        super().__init__(channel)
        self.settings = settings
        self.proxy_manager = proxy_manager
        self.connected = False
        self.starts = 0
        self.stops = 0
        self.proxy_reloads = 0

    async def start(self) -> None:
        self.starts += 1
        await super().start()

    async def stop(self) -> None:
        self.stops += 1
        await super().stop()

    async def reload_proxy(self, config: ProxyConfig) -> None:
        self.proxy_reloads += 1


def stub_adapter(monkeypatch: pytest.MonkeyPatch, channel: ChannelType) -> None:
    module, name = _ADAPTER_IMPORTS[channel]
    monkeypatch.setattr(
        import_module(f"muse_connect.channels.{module}"), name, partial(RecordingAdapter, channel)
    )


@pytest.fixture
def runtime(tmp_path: Path) -> Iterator[tuple[TestClient, AppContext]]:
    app = main.build_runtime(runtime_settings(tmp_path))
    with TestClient(app, headers=_HEADERS) as client:
        yield client, app.state.context


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/settings", None),
        ("PUT", "/api/settings", {"voice": {"stt_model": "example"}}),
        ("POST", "/api/settings/reset", {}),
        ("POST", "/api/settings/tts/test", {}),
        ("GET", "/api/system/about", None),
        ("GET", "/api/system/update-check", None),
    ],
)
def test_admin_routes_require_bearer_auth(runtime, monkeypatch, method, path, body) -> None:
    client, context = runtime
    update_check = AsyncMock()
    monkeypatch.setattr(context.update_checker, "check", update_check)
    client.headers.pop("authorization")
    rejected = client.request(method, path, params={"token": _TOKEN}, json=body)
    assert rejected.status_code == 401
    update_check.assert_not_awaited()


def test_get_settings_contract_masks_every_configured_secret(runtime) -> None:
    client, _ = runtime
    response = client.get("/api/settings")
    assert response.status_code == 200
    view = response.json()
    assert view.keys() == {"source", "secret_mask", "channels", "voice", "muse", "acp", "update", "api"}
    assert view["source"] == "env"
    assert view["secret_mask"] == "••••••••"
    assert view["channels"].keys() == set(IM_CHANNELS)
    assert view["channels"]["qq_bot"]["webhook_path"] == "/webhooks/qq-bot"
    assert view["channels"]["feishu"]["webhook_path"] == "/webhooks/feishu"
    assert view["channels"]["feishu"]["has_app_secret"] is True
    assert view["channels"]["feishu"]["app_secret"] == SECRET_MASK
    assert view["muse"]["interject_enabled"] is True
    assert view["voice"]["has_stt_api_key"] is True
    assert view["voice"]["stt_api_key"] == SECRET_MASK
    assert view["voice"]["tts_api_key"] == SECRET_MASK and view["voice"]["has_tts_api_key"]
    assert all(secret not in response.text for secret in (_STT_KEY, _TTS_KEY, _FEISHU_SECRET))


def test_put_settings_applies_voice_muse_acp_and_channel_fields(runtime, monkeypatch) -> None:
    client, context = runtime
    wake = Mock(wraps=context.watcher.wake)
    monkeypatch.setattr(context.watcher, "wake", wake)
    response = client.put(
        "/api/settings",
        json={
            "channels": {"feishu": {"mode": "webhook", "app_secret": SECRET_MASK}},
            "voice": {
                "stt_api_base_url": "https://speech.example/v1",
                "stt_api_key": SECRET_MASK,
                "stt_model": "live-transcription",
                "tts_voice": "en-US-JennyNeural",
                "tts_rate": "+10%",
                "tts_default_mode": "off",
            },
            "muse": {
                "watch_interval_sec": 4.5,
                "reply_timeout_sec": 90,
                "interject_enabled": False,
            },
            "acp": {"enabled": False, "approval_mode": "read_only"},
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "reloaded_sections": ["acp", "feishu", "muse", "voice"],
        "settings": client.get("/api/settings").json(),
        "channel_statuses": [],
    }
    assert response.json()["settings"]["source"] == "runtime"
    assert context.settings.stt_api_key == _STT_KEY
    assert context.settings.feishu_app_secret == _FEISHU_SECRET
    assert context.settings.muse_reply_timeout_sec == 90
    assert context.settings.muse_interject_enabled is False
    assert response.json()["settings"]["muse"]["interject_enabled"] is False
    assert context.watcher.poll_interval == 4.5
    wake.assert_called_once_with()
    media = client.get("/api/status").json()["media"]
    assert media["stt_configured"] is True
    assert media["stt_model"] == "live-transcription"
    assert media["tts_voice"] == "en-US-JennyNeural"
    assert media["tts_default_mode"] == "off"

    def transcribe(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://speech.example/v1/audio/transcriptions"
        assert request.headers["authorization"] == f"Bearer {_STT_KEY}"
        assert b"live-transcription" in request.content
        return httpx.Response(200, json={"text": "transcribed"})

    proxy_kwargs = context.proxy_manager.httpx_client_kwargs
    monkeypatch.setattr(
        context.proxy_manager,
        "httpx_client_kwargs",
        lambda scope, **kwargs: (
            proxy_kwargs(scope, **kwargs) | {"transport": httpx.MockTransport(transcribe)}
        ),
    )
    audio = context.settings.media_dir / "voice-fixture.wav"
    audio.write_bytes(b"mock audio")
    assert client.portal.call(context.stt.transcribe, audio) == "transcribed"

    communicate = Mock()
    communicate.return_value.save = AsyncMock()
    monkeypatch.setattr(tts.edge_tts, "Communicate", communicate)
    client.portal.call(context.tts.synthesize, "Hot reload", context.settings.media_dir)
    assert communicate.call_args.kwargs["voice"] == "en-US-JennyNeural"
    assert communicate.call_args.kwargs["rate"] == "+10%"

    assert client.get("/api/acp/status").json()["approval_mode"] == "read_only"
    assert client.post("/api/acp/sessions", json={"title": "Blocked"}).status_code == 400
    activity = client.get("/api/activities").json()["activities"][-1]
    assert (activity["kind"], activity["title"]) == ("system", "已更新系统设置")
    assert _STT_KEY not in str(activity) and _FEISHU_SECRET not in str(activity)


def _tts_transport(context, monkeypatch, handler):
    client_kwargs = context.proxy_manager.httpx_client_kwargs

    def routed(scope, **kwargs):
        assert scope == "tts"
        return client_kwargs(scope, **kwargs) | {"transport": httpx.MockTransport(handler)}

    monkeypatch.setattr(context.proxy_manager, "httpx_client_kwargs", routed)


def test_tts_settings_hot_reload_and_preview_returns_downloadable_mp3(runtime, monkeypatch):
    client, context = runtime
    live_tts = context.tts
    response = client.put(
        "/api/settings",
        json={
            "voice": {
                "tts_provider": "cartesia",
                "tts_api_key": SECRET_MASK,
                "tts_voice": "saved-voice",
            }
        },
    )
    assert response.status_code == 200 and response.json()["reloaded_sections"] == ["voice"]
    assert context.tts is live_tts and live_tts.provider_name() == "cartesia"
    media = client.get("/api/status").json()["media"]
    assert media == client.get("/api/info/overview").json()["media"]
    assert (
        media["tts_provider"],
        media["tts_configured"],
        media["tts_model"],
        media["tts_voice"],
    ) == ("cartesia", True, "sonic-3.6", "saved-voice")
    posted = []
    audio = b"ID3short-test-mp3"

    def synthesize(request):
        posted.append((str(request.url), json.loads(request.content)))
        assert request.headers["Authorization"] == f"Bearer {_TTS_KEY}"
        return httpx.Response(200, content=audio, headers={"Content-Type": "audio/mpeg"})

    _tts_transport(context, monkeypatch, synthesize)
    saved_preview = client.post("/api/settings/tts/test")
    assert saved_preview.status_code == 200
    assert saved_preview.json()["ok"] and saved_preview.json()["voice"] == "saved-voice"
    assert posted[0][0] == "https://api.cartesia.ai/tts/bytes"
    assert posted[0][1]["transcript"] == "你好，这是 MuseConnect 语音合成测试。"

    before = client.get("/api/settings").json()
    persisted = client.portal.call(context.store.get_kv, SETTINGS_KV_KEY)
    response = client.post(
        "/api/settings/tts/test",
        json={
            "text": "**试听**",
            "voice": {
                "tts_provider": "openai",
                "tts_api_key": SECRET_MASK,
                "tts_voice": "",
                "tts_rate": "1.25",
            },
        },
    )
    result = response.json()
    assert response.status_code == 200
    assert result == {
        "ok": True,
        "provider": "openai",
        "model": "tts-1",
        "voice": "alloy",
        "mime_type": "audio/mpeg",
        "size_bytes": len(audio),
        "duration_ms": result["duration_ms"],
        "audio_url": result["audio_url"],
        "error": None,
        "auth_failed": False,
    }
    assert isinstance(result["duration_ms"], int) and result["duration_ms"] >= 0
    assert result["audio_url"].startswith("/api/media/tts-") and result["audio_url"].endswith(
        ".mp3"
    )
    download = client.get(result["audio_url"])
    assert download.status_code == 200 and download.content == audio
    assert download.headers["content-type"] == "audio/mpeg"
    assert posted[1] == (
        "https://api.openai.com/v1/audio/speech",
        {
            "model": "tts-1",
            "input": "试听",
            "voice": "alloy",
            "response_format": "mp3",
            "speed": 1.25,
        },
    )
    assert _TTS_KEY not in response.text
    assert client.get("/api/settings").json() == before and context.settings.tts_api_key == _TTS_KEY
    assert client.portal.call(context.store.get_kv, SETTINGS_KV_KEY) == persisted


def test_tts_preview_auth_error_records_console_alert_without_exposing_draft_key(
    runtime, monkeypatch
):
    client, context = runtime
    key = "draft-cartesia-secret"

    def synthesize(request):
        assert request.headers["Authorization"] == f"Bearer {key}"
        return httpx.Response(403, json={"error": f"Invalid API Key: {key}"})

    _tts_transport(context, monkeypatch, synthesize)
    response = client.post(
        "/api/settings/tts/test",
        json={
            "voice": {
                "tts_provider": "cartesia",
                "tts_api_key": key,
                "tts_voice": "draft-voice",
            }
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert not result["ok"] and result["auth_failed"] and result["audio_url"] is None
    assert (result["provider"], result["model"], result["voice"]) == (
        "cartesia",
        "sonic-3.6",
        "draft-voice",
    )
    assert "HTTP 403" in result["error"] and key not in response.text
    activity_response = client.get("/api/activities")
    assert key not in activity_response.text
    (event,) = activity_response.json()["activities"]
    assert (event["level"], event["kind"], event["title"], event["channel"]) == (
        "error",
        "media",
        "TTS 密钥无效或已失效",
        "web",
    )
    assert event["detail"] == result["error"]
    assert event["metadata"] == {"provider": "cartesia", "status_code": 403}
    assert context.settings.tts_api_key == _TTS_KEY and context.settings.tts_provider == "edge"
    assert client.portal.call(context.store.get_kv, SETTINGS_KV_KEY) is None
    assert not list(context.settings.media_dir.glob("tts-*"))


def test_tts_preview_empty_key_clears_only_draft_and_saved_clear_is_explicit(runtime, monkeypatch):
    client, context = runtime
    communicate = Mock()
    monkeypatch.setattr(tts.edge_tts, "Communicate", communicate)
    response = client.post(
        "/api/settings/tts/test",
        json={
            "voice": {
                "tts_provider": "cartesia",
                "tts_api_key": "",
            }
        },
    )
    result = response.json()
    assert response.status_code == 200
    assert not result["ok"] and not result["auth_failed"] and result["audio_url"] is None
    assert result["error"] == "请先配置 Cartesia API Key。" and result["provider"] == "cartesia"
    communicate.assert_not_called()
    assert context.settings.tts_api_key == _TTS_KEY

    unchanged = client.put("/api/settings", json={"voice": {"tts_api_key": ""}})
    assert unchanged.status_code == 200 and unchanged.json()["reloaded_sections"] == []
    assert unchanged.json()["settings"]["voice"]["has_tts_api_key"]
    cleared = client.put("/api/settings", json={"voice": {"clear_tts_api_key": True}})
    assert cleared.status_code == 200 and cleared.json()["reloaded_sections"] == ["voice"]
    assert not cleared.json()["settings"]["voice"]["has_tts_api_key"]
    assert context.settings.tts_api_key == ""


@pytest.mark.parametrize(
    "body",
    [
        '{"voice":{"tts_api_key":"validation-fixture","tts_custom_body":"[]"}}',
        '{"text":["validation-fixture"]}',
        '{"voice":{"validation-fixture":"invalid"}}',
        '{"voice":{"tts_api_key":"validation-fixture"',
    ],
)
def test_tts_preview_validation_returns_safe_failure(runtime, body):
    client, context = runtime
    response = client.post(
        "/api/settings/tts/test", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 200 and "validation-fixture" not in response.text
    result = response.json()
    assert not result["ok"] and not result["auth_failed"] and result["audio_url"] is None
    assert result["error"] and context.settings.tts_api_key == _TTS_KEY
    activity_response = client.get("/api/activities")
    assert "validation-fixture" not in activity_response.text
    assert activity_response.json()["activities"][-1]["level"] == "warn"


def test_tts_preview_respects_proxy_only(tmp_path, monkeypatch):
    app = main.build_runtime(runtime_settings(tmp_path, PROXY_ONLY=True, PROXY_ENABLED=False))
    factory = Mock()
    monkeypatch.setattr(tts.httpx, "AsyncClient", factory)
    with TestClient(app, headers=_HEADERS) as client:
        response = client.post("/api/settings/tts/test", json={"voice": {"tts_provider": "openai"}})
        assert response.status_code == 200
        assert not response.json()["ok"] and "仅走代理" in response.json()["error"]
        assert client.get("/api/activities").json()["activities"][-1]["level"] == "warn"
    factory.assert_not_called()


def test_tts_preview_sanitizes_unexpected_errors(runtime, monkeypatch):
    client, _ = runtime
    synthesize = AsyncMock(side_effect=RuntimeError(f"Unexpected error with {_TTS_KEY}"))
    monkeypatch.setattr(tts.TTSClient, "synthesize", synthesize)
    response = client.post("/api/settings/tts/test", json={"voice": {"tts_provider": "openai"}})
    assert response.status_code == 200
    assert not response.json()["ok"] and not response.json()["auth_failed"]
    assert response.json()["audio_url"] is None and _TTS_KEY not in response.text
    assert synthesize.await_args.kwargs == {"fmt": "mp3", "strict": True}
    activities = client.get("/api/activities")
    assert (
        _TTS_KEY not in activities.text and activities.json()["activities"][-1]["level"] == "warn"
    )


def test_tts_preview_does_not_publish_wav_as_mp3_without_ffmpeg(runtime, monkeypatch):
    client, context = runtime
    _tts_transport(
        context,
        monkeypatch,
        lambda _: httpx.Response(
            200,
            content=b"RIFF\x04\x00\x00\x00WAVE",
        ),
    )
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: False)
    response = client.post(
        "/api/settings/tts/test",
        json={
            "voice": {
                "tts_provider": "custom",
                "tts_api_base_url": "http://localhost/generate",
                "tts_api_key": "",
            }
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert not result["ok"] and result["audio_url"] is None and "FFmpeg" in result["error"]
    assert not list(context.settings.media_dir.glob("tts-*"))


@pytest.mark.parametrize(
    ("method", "path", "raw_body"),
    [
        ("PUT", "/api/settings", b'{"voice":'),
        ("PUT", "/api/settings", b'["test-secret"]'),
        (
            "PUT",
            "/api/settings",
            b'{"voice":{"stt_api_key":"test-secret","tts_default_mode":"bad"}}',
        ),
        ("POST", "/api/settings/reset", b'{"section":"unknown"}'),
        ("POST", "/api/settings/reset", b'{"section":["voice"]}'),
        ("POST", "/api/settings/reset", b'{"sectoin":"voice"}'),
    ],
)
def test_setting_validation_reports_400_without_persisting(runtime, method, path, raw_body) -> None:
    client, _ = runtime
    before = client.get("/api/settings").json()
    rejected = client.request(
        method, path, content=raw_body, headers={"Content-Type": "application/json"}
    )
    assert rejected.status_code == 400
    assert isinstance(rejected.json()["detail"], str)
    assert "test-secret" not in rejected.text
    assert client.get("/api/settings").json() == before
    assert client.get("/api/activities").json()["activities"] == []


@pytest.mark.parametrize("send_empty_json", [False, True])
def test_reset_restores_one_section_then_all(runtime, send_empty_json) -> None:
    client, context = runtime
    before = client.get("/api/settings").json()
    change = client.put(
        "/api/settings",
        json={"voice": {"stt_api_key": ""}, "muse": {"watch_interval_sec": 8}},
    )
    assert change.status_code == 200
    assert change.json()["settings"]["voice"]["stt_api_key"] == ""
    assert change.json()["settings"]["voice"]["has_stt_api_key"] is False
    assert context.settings.stt_api_key == ""

    reset_voice = client.post("/api/settings/reset", json={"section": "voice"})
    assert reset_voice.status_code == 200
    assert reset_voice.json() == {
        "ok": True,
        "reloaded_sections": ["voice"],
        "settings": {**before, "source": "runtime", "muse": change.json()["settings"]["muse"]},
        "channel_statuses": [],
    }
    assert context.settings.stt_api_key == _STT_KEY
    assert context.watcher.poll_interval == 8

    reset_all = client.post("/api/settings/reset", **({"json": {}} if send_empty_json else {}))
    assert reset_all.status_code == 200
    assert reset_all.json() == {
        "ok": True,
        "reloaded_sections": ["muse"],
        "settings": before,
        "channel_statuses": [],
    }
    assert context.watcher.poll_interval == before["muse"]["watch_interval_sec"]
    activity = client.get("/api/activities").json()["activities"]
    assert [event["kind"] for event in activity] == ["system", "system", "system"]


def test_about_reports_versions_uptime_and_channels_for_legacy_context(tmp_path) -> None:
    context = make_context(runtime_settings(tmp_path))
    context.started_at = utc_now() - timedelta(seconds=120)
    feishu = FakeChannel(ChannelType.FEISHU)
    feishu.connected = False
    context.channels.register(feishu)
    with TestClient(create_app(context), headers=_HEADERS) as client:
        response = client.get("/api/system/about")
        assert response.status_code == 200
        assert client.get("/api/settings").json()["source"] == "env"
    about = response.json()
    assert about["name"] == "MuseConnect"
    assert about["version"] == __version__
    assert about["python_version"] == sys.version.split()[0]
    assert about["muse_cli_version"] == metadata.version("muse-cli")
    assert about["mock_mode"] is True
    assert datetime.fromisoformat(about["started_at"]) == context.started_at
    assert about["uptime_seconds"] >= 120
    assert set(about["enabled_channels"]) == {"qq", "feishu"}
    assert about["connected_channels"] == ["qq"]


def test_update_check_force_bypasses_cache_and_reports_network_errors(runtime, monkeypatch) -> None:
    client, context = runtime
    latest = f"{int(__version__.split('.')[0]) + 1}.0.0"
    responses = iter([f"v{latest}", f"v{__version__}", None])
    requests: list[httpx.Request] = []

    def release(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        tag = next(responses)
        if tag is None:
            raise httpx.ConnectError("network unavailable", request=request)
        return httpx.Response(
            200,
            json={
                "tag_name": tag,
                "name": "Release fixture",
                "html_url": f"https://github.com/znc15/MuseConnect/releases/tag/{tag}",
                "body": "Release notes",
                "published_at": "2026-12-08T12:00:00Z",
            },
        )

    client_kwargs = context.proxy_manager.httpx_client_kwargs

    def transport_kwargs(scope, **kwargs):
        assert scope == "update_check"
        return client_kwargs(scope, **kwargs) | {"transport": httpx.MockTransport(release)}

    monkeypatch.setattr(context.proxy_manager, "httpx_client_kwargs", transport_kwargs)
    path = "/api/system/update-check"
    available = client.get(path)
    assert available.status_code == 200
    assert available.json()["current_version"] == __version__
    assert available.json()["latest_version"] == latest
    assert available.json()["has_update"] is True
    assert available.json()["release_notes"] == "Release notes"
    assert client.get(path, params={"force": "false"}).json() == available.json()
    assert len(requests) == 1
    assert requests[0].url == "https://api.github.com/repos/znc15/MuseConnect/releases/latest"

    current = client.get(path, params={"force": "true"})
    assert current.status_code == 200
    assert current.json()["latest_version"] == __version__
    assert current.json()["has_update"] is False
    assert current.json()["error"] is None

    failed = client.get(path, params={"force": "true"})
    assert failed.status_code == 200
    assert failed.json()["current_version"] == __version__
    assert failed.json()["latest_version"] is None
    assert failed.json()["has_update"] is False
    assert "network unavailable" in failed.json()["error"]
    assert len(requests) == 3


@pytest.mark.parametrize(
    ("channel", "path", "unavailable", "header", "raw_body", "reply"),
    [
        (
            ChannelType.QQ_BOT,
            "/webhooks/qq-bot",
            "官方 QQ Bot 渠道未启用。",
            "X-Signature-Ed25519",
            b' { "op": 13, "d": {"plain_token": "qq-check"} }\n',
            {"plain_token": "qq-check", "signature": "proof"},
        ),
        (
            ChannelType.FEISHU,
            "/webhooks/feishu",
            "飞书渠道未启用。",
            "X-Lark-Signature",
            b' { "type": "url_verification", "challenge": "lark-check" }\n',
            {"challenge": "lark-check"},
        ),
    ],
)
def test_webhook_dispatch_without_web_admin_auth(
    runtime, monkeypatch, channel, path, unavailable, header, raw_body, reply
) -> None:
    client, context = runtime
    stub_adapter(monkeypatch, channel)
    client.headers.pop("authorization")
    headers = {"Content-Type": "application/json", header: "platform-proof"}
    disabled = client.post(path, content=raw_body, headers=headers)
    assert disabled.status_code == 404 and disabled.json() == {"detail": unavailable}

    enabled = client.put(
        "/api/settings",
        headers=_HEADERS,
        json={"channels": {channel.value: {"enabled": True, "mode": "webhook"}}},
    )
    assert enabled.status_code == 200
    adapter = context.channels.get(channel)
    assert isinstance(adapter, RecordingAdapter) and adapter.starts == 1
    adapter.handle_webhook = AsyncMock(side_effect=[(200, reply), (401, {"error": "bad proof"})])

    accepted = client.post(path, content=raw_body, headers=headers)
    assert accepted.status_code == 200 and accepted.json() == reply
    body, forwarded_headers = adapter.handle_webhook.await_args.args
    assert body == raw_body and forwarded_headers[header.lower()] == "platform-proof"
    assert "authorization" not in forwarded_headers
    rejected = client.post(path, content=raw_body, headers=headers | {header: "bad"})
    assert rejected.status_code == 401 and rejected.json() == {"error": "bad proof"}


def test_all_six_adapters_start_reload_and_stop_without_restart(runtime, monkeypatch) -> None:
    client, context = runtime
    for channel in IM_CHANNELS:
        stub_adapter(monkeypatch, channel)
    channels = {channel.value: {"enabled": True} for channel in IM_CHANNELS}
    channels["qq"]["mode"] = "forward"
    response = client.put("/api/settings", json={"channels": channels})
    assert response.status_code == 200
    assert response.json()["reloaded_sections"] == sorted(channels)
    active = {channel: context.channels.get(channel) for channel in IM_CHANNELS}
    for adapter in active.values():
        assert isinstance(adapter, RecordingAdapter) and adapter.starts == 1
        assert (
            adapter.settings is context.settings and adapter.proxy_manager is context.proxy_manager
        )
        assert adapter._handler == context.router.handle_inbound
        assert adapter._reaction_handler == context.router.handle_reaction
    statuses = [status.model_dump(mode="json") for status in context.channels.statuses()]
    assert response.json()["channel_statuses"] == statuses
    assert {
        status["channel"]: status for status in client.get("/api/status").json()["channels"]
    } == {status["channel"]: status for status in statuses}

    def change_proxy(port: int) -> None:
        result = client.put(
            "/api/proxy", json={"enabled": True, "default_proxy": f"http://proxy.local:{port}"}
        )
        assert result.status_code == 200

    change_proxy(8080)
    assert all(adapter.proxy_reloads == 1 for adapter in active.values())

    replaced = client.put(
        "/api/settings",
        json={"channels": {"qq": {"mode": "reverse"}, "discord": {"bot_token": "new-token"}}},
    )
    assert replaced.status_code == 200
    qq = context.channels.get(ChannelType.QQ)
    discord = context.channels.get(ChannelType.DISCORD)
    assert qq is not active[ChannelType.QQ] and qq.starts == 1
    assert discord is not active[ChannelType.DISCORD] and discord.starts == 1
    assert active[ChannelType.QQ].stops == active[ChannelType.DISCORD].stops == 1
    change_proxy(8081)
    assert qq.proxy_reloads == 0 and discord.proxy_reloads == 1
    assert active[ChannelType.QQ].proxy_reloads == active[ChannelType.DISCORD].proxy_reloads == 1

    stopped = client.post("/api/settings/reset")
    assert stopped.status_code == 200 and stopped.json()["channel_statuses"] == []
    assert context.channels.all() == []
    assert context.onebot_adapter is None
    assert all(adapter.stops == 1 for adapter in active.values())
    assert qq.stops == discord.stops == 1
    change_proxy(8082)
    assert qq.proxy_reloads == 0 and discord.proxy_reloads == 1
    assert active[ChannelType.TELEGRAM].proxy_reloads == 2


def test_reverse_onebot_websocket_uses_replacement_adapter(runtime) -> None:
    client, context = runtime
    path = "/onebot/v11/ws"
    enabled = client.put(
        "/api/settings",
        json={"channels": {"qq": {"enabled": True, "mode": "reverse", "access_token": "first"}}},
    )
    assert enabled.status_code == 200
    first = context.channels.get(ChannelType.QQ)
    with client.websocket_connect(path, headers={"Authorization": "Bearer first"}) as socket:
        replaced = client.put(
            "/api/settings", json={"channels": {"qq": {"access_token": "second"}}}
        )
        assert replaced.status_code == 200
        assert context.channels.get(ChannelType.QQ) is not first
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
        assert closed.value.code == 1001

    with pytest.raises(WebSocketDisconnect) as rejected:
        with client.websocket_connect(path, headers={"Authorization": "Bearer first"}):
            pytest.fail("Stale OneBot token was accepted")
    assert rejected.value.code == 1008

    with client.websocket_connect(path, headers={"Authorization": "Bearer second"}) as socket:
        turned_off = client.put("/api/settings", json={"channels": {"qq": {"enabled": False}}})
        assert turned_off.status_code == 200
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
        assert closed.value.code == 1001
    with pytest.raises(WebSocketDisconnect) as disabled:
        with client.websocket_connect(path, headers={"Authorization": "Bearer second"}):
            pytest.fail("Disabled OneBot channel accepted a connection")
    assert disabled.value.code == 1008


async def test_inflight_proxy_change_skips_the_detached_adapter(tmp_path, monkeypatch) -> None:
    stub_adapter(monkeypatch, ChannelType.TELEGRAM)
    app = main.build_runtime(runtime_settings(tmp_path))
    context = app.state.context
    notified = asyncio.Event()
    resume = asyncio.Event()

    async def first_listener(_config: ProxyConfig) -> None:
        notified.set()
        await resume.wait()

    async with app.router.lifespan_context(app):
        context.proxy_manager.add_change_listener(first_listener)
        await context.settings_manager.update(
            context.store, {"channels": {"telegram": {"enabled": True}}}
        )
        old = context.channels.get(ChannelType.TELEGRAM)
        proxy_update = asyncio.create_task(
            context.proxy_manager.update(
                context.store,
                ProxyUpdateRequest(enabled=True, default_proxy="http://proxy.local:8080"),
            )
        )
        try:
            await asyncio.wait_for(notified.wait(), timeout=2)
            await context.settings_manager.reset_to_env(context.store, section="telegram")
        finally:
            resume.set()
            await proxy_update
        assert old.stops == 1 and old.proxy_reloads == 0
        assert context.channels.get(ChannelType.TELEGRAM) is None


async def test_persisted_settings_take_effect_before_startup(tmp_path, monkeypatch) -> None:
    settings = runtime_settings(tmp_path, MUSE_CONNECT_MOCK=False)
    seeded = StateStore(settings.db_path)
    await seeded.initialize()
    try:
        await RuntimeSettingsManager(settings.model_copy()).update(
            seeded,
            {"channels": {"discord": {"enabled": True}}, "muse": {"watch_interval_sec": 6.5}},
        )
    finally:
        await seeded.close()

    class StartupGateway(FakeMuse):
        async def connect(self) -> GatewayStatus:
            assert settings.discord_enabled and settings.muse_watch_interval_sec == 6.5
            return await super().connect()

    stub_adapter(monkeypatch, ChannelType.DISCORD)
    monkeypatch.setattr(main, "_build_gateway", lambda settings, *, proxy_manager: StartupGateway())
    app = main.build_runtime(settings)
    context = app.state.context
    async with app.router.lifespan_context(app):
        discord = context.channels.get(ChannelType.DISCORD)
        assert isinstance(discord, RecordingAdapter) and discord.starts == 1
        assert context.watcher.poll_interval == 6.5
        assert context.settings_manager.to_view()["source"] == "runtime"
    assert discord.stops == 1 and context.channels.all() == []
