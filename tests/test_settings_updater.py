from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from muse_connect import __version__
from muse_connect.channels.base import ChannelRegistry
from muse_connect.config import Settings
from muse_connect.core import updater
from muse_connect.core.push import PushConfigManager
from muse_connect.core.router import MessageRouter
from muse_connect.core.settings_manager import SECRET_MASK, SETTINGS_KV_KEY, RuntimeSettingsManager
from muse_connect.core.updater import UpdateChecker, is_newer_version, parse_semver
from muse_connect.models import (
    IM_CHANNELS,
    ChannelType,
    ChatScope,
    MuseMessage,
    SessionBinding,
    VoiceMode,
)
from muse_connect.proxy import ProxyManager
from muse_connect.store import StateStore
from tests.test_router import FakeChannel, FakeMuse, inbound

_NEW_CHANNELS = (ChannelType.QQ_BOT, ChannelType.FEISHU, ChannelType.DINGTALK, ChannelType.DISCORD)
_SECRETS = (
    ("qq", "access_token", "onebot_access_token"),
    ("qq_bot", "client_secret", "qq_bot_client_secret"),
    ("telegram", "bot_token", "telegram_bot_token"),
    ("feishu", "app_secret", "feishu_app_secret"),
    ("feishu", "verification_token", "feishu_verification_token"),
    ("feishu", "encrypt_key", "feishu_encrypt_key"),
    ("dingtalk", "client_secret", "dingtalk_client_secret"),
    ("discord", "bot_token", "discord_bot_token"),
    ("voice", "stt_api_key", "stt_api_key"),
    ("api", "keys", "api_keys"),
)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.model_construct(muse_connect_data_dir=tmp_path, muse_connect_mock=True)


@pytest.fixture
async def store(settings: Settings) -> AsyncIterator[StateStore]:
    state = StateStore(settings.db_path)
    await state.initialize()
    try:
        yield state
    finally:
        await state.close()


def test_settings_view_matches_the_api_contract(settings: Settings) -> None:
    allowlists = {"admin_users": "", "allowed_users": "", "allowed_groups": ""}
    assert RuntimeSettingsManager(settings).to_view() == {
        "source": "env",
        "secret_mask": "••••••••",
        "channels": {
            "qq": {
                "enabled": False,
                "mode": "reverse",
                "forward_ws_url": "ws://127.0.0.1:3001",
                "access_token": "",
                "has_access_token": False,
                **allowlists,
            },
            "qq_bot": {
                "enabled": False,
                "mode": "websocket",
                "sandbox": False,
                "app_id": "",
                "client_secret": "",
                "has_client_secret": False,
                **allowlists,
                "webhook_path": "/webhooks/qq-bot",
            },
            "telegram": {
                "enabled": False,
                "bot_token": "",
                "has_bot_token": False,
                **allowlists,
                "sync_commands": True,
                "reactions_enabled": True,
                "reaction_approvals": True,
                "parse_mode": "HTML",
            },
            "feishu": {
                "enabled": False,
                "mode": "long_connection",
                "domain": "feishu",
                "app_id": "",
                "app_secret": "",
                "has_app_secret": False,
                "verification_token": "",
                "has_verification_token": False,
                "encrypt_key": "",
                "has_encrypt_key": False,
                **allowlists,
                "webhook_path": "/webhooks/feishu",
            },
            "dingtalk": {
                "enabled": False,
                "client_id": "",
                "client_secret": "",
                "has_client_secret": False,
                "robot_code": "",
                **allowlists,
            },
            "discord": {
                "enabled": False,
                "bot_token": "",
                "has_bot_token": False,
                **allowlists,
            },
        },
        "voice": {
            "stt_api_base_url": "",
            "stt_api_key": "",
            "has_stt_api_key": False,
            "stt_model": "whisper-1",
            "stt_language": "zh",
            "tts_provider": "edge",
            "tts_api_base_url": "",
            "tts_api_key": "",
            "has_tts_api_key": False,
            "tts_model": "",
            "tts_language": "",
            "tts_voice": "zh-CN-XiaoxiaoNeural",
            "tts_rate": "+0%",
            "tts_default_mode": "auto",
            "tts_cartesia_version": "2026-08-14",
            "tts_custom_headers": "",
            "tts_custom_body": "",
        },
        "muse": {
            "watch_interval_sec": 2.5,
            "reply_timeout_sec": 240.0,
            "reply_quiet_sec": 1.5,
            "media_quiet_sec": 15.0,
            "interject_enabled": True,
            "yolo_mode": False,
        },
        "acp": {
            "enabled": True,
            "default_mode": "local_coding",
            "approval_mode": "ask",
            "allow_outside_cwd": False,
            "project_instructions": True,
            "persist_sessions": True,
            "compact_threshold_chars": 240000,
            "warm_pool_size": 1,
        },
        "api": {
            "enabled": True,
            "keys": "",
            "has_keys": False,
            "default_mode": "side",
            "tools_enabled": True,
            "max_prompt_chars": 200000,
            "side_idle_hours": 72,
            "files_enabled": True,
            "file_max_bytes": 2097152,
            "file_total_bytes": 20971520,
            "file_ttl_hours": 24,
            "conversations_enabled": True,
            "lock_timeout_sec": 120,
            "tool_validation": True,
            "tool_repair_retries": 1,
            "tool_repeat_limit": 3,
            "tool_nudge": True,
            "rate_limit_per_min": 0,
            "max_concurrency": 8,
            "retry_max": 2,
        },
        "update": {"repo": "znc15/MuseConnect"},
    }


def _section(view: dict[str, Any], section: str) -> dict[str, Any]:
    return view["channels"][section] if section in IM_CHANNELS else view[section]


def _payload(section: str, fields: dict[str, Any]) -> dict[str, Any]:
    return {"channels": {section: fields}} if section in IM_CHANNELS else {section: fields}


@pytest.mark.parametrize(("section", "key", "attr"), _SECRETS)
async def test_settings_secret_mask_replace_and_clear(
    settings: Settings, store: StateStore, section: str, key: str, attr: str
) -> None:
    setattr(settings, attr, "fixture-env-secret")
    manager = RuntimeSettingsManager(settings)
    before = manager.to_view()
    assert _section(before, section)[key] == SECRET_MASK
    assert _section(before, section)[f"has_{key}"] is True
    assert "fixture-env-secret" not in json.dumps(before)

    # A full masked view can be submitted unchanged, including its read-only metadata.
    assert await manager.update(store, before) == (before, [])
    assert await manager.update(store, _payload(section, {f"clear_{key}": True})) == (before, [])
    assert getattr(settings, attr) == "fixture-env-secret"

    updated, changed = await manager.update(store, _payload(section, {key: "fixture-new-secret"}))
    assert changed == [section] and updated["source"] == "runtime"
    assert _section(updated, section)[key] == SECRET_MASK
    assert _section(updated, section)[f"has_{key}"] is True
    assert "fixture-new-secret" not in json.dumps(updated)
    assert getattr(settings, attr) == "fixture-new-secret"
    assert await manager.update(store, _payload(section, {key: SECRET_MASK})) == (updated, [])

    cleared, changed = await manager.update(store, _payload(section, {key: ""}))
    assert changed == [section] and getattr(settings, attr) == ""
    assert _section(cleared, section)[key] == ""
    assert _section(cleared, section)[f"has_{key}"] is False
    assert json.loads(await store.get_kv(SETTINGS_KV_KEY) or "{}") == {attr: ""}


async def test_tts_key_requires_explicit_clear_in_saved_settings(
    settings: Settings, store: StateStore
) -> None:
    settings.tts_api_key = "env-tts-key"
    startup = settings.model_copy()
    manager = RuntimeSettingsManager(settings)
    saved = manager.to_view()["voice"]
    assert saved["tts_api_key"] == SECRET_MASK and saved["has_tts_api_key"]

    view, changed = await manager.update(
        store,
        {
            "voice": {
                "tts_provider": "cartesia",
                "tts_api_key": "updated-tts-key",
                "tts_voice": "cartesia-voice",
            }
        },
    )
    assert changed == ["voice"] and settings.tts_api_key == "updated-tts-key"
    assert view["voice"]["tts_api_key"] == SECRET_MASK and "updated-tts-key" not in json.dumps(view)
    for value in ("", " ", SECRET_MASK):
        assert await manager.update(store, {"voice": {"tts_api_key": value}}) == (view, [])
    assert manager.voice_candidate({}).tts_api_key == "updated-tts-key"
    assert manager.voice_candidate({"tts_api_key": SECRET_MASK}).tts_api_key == "updated-tts-key"
    assert manager.voice_candidate({"tts_api_key": ""}).tts_api_key == ""
    assert settings.tts_api_key == "updated-tts-key"

    cleared, changed = await manager.update(
        store,
        {
            "voice": {
                "clear_tts_api_key": True,
                "tts_api_key": SECRET_MASK,
            }
        },
    )
    assert changed == ["voice"] and settings.tts_api_key == ""
    assert not cleared["voice"]["has_tts_api_key"] and cleared["voice"]["tts_api_key"] == ""
    assert await RuntimeSettingsManager(startup).load_from_store(store) == cleared
    assert startup.tts_api_key == ""


async def test_custom_tts_validates_merged_settings_and_hot_reloads(
    settings: Settings, store: StateStore
) -> None:
    manager = RuntimeSettingsManager(settings)
    events = []

    async def on_change(sections):
        events.append((sections, settings.tts_provider, settings.tts_api_base_url))

    manager.add_change_listener(on_change)
    message = "使用自定义 HTTP TTS 时，voice.tts_api_base_url 须为有效的 http:// 或 https:// 地址。"
    with pytest.raises(ValueError, match=re.escape(message)):
        await manager.update(store, {"voice": {"tts_provider": "custom", "tts_model": "test"}})
    assert settings.tts_provider == "edge" and settings.tts_model == ""
    assert await store.get_kv(SETTINGS_KV_KEY) is None and not events

    url = "http://[::1]:8880/generate?format=mp3"
    voice = {
        "tts_provider": "custom",
        "tts_api_base_url": url,
        "tts_custom_headers": '{"X-Token":"{{api_key}}","X-Feature":true}',
        "tts_custom_body": '{"input":"{{text}}","speed":"{{speed}}"}',
    }
    view, changed = await manager.update(store, {"voice": voice})
    assert changed == ["voice"] and events == [({"voice"}, "custom", url)]
    assert all(view["voice"][key] == value for key, value in voice.items())
    with pytest.raises(ValueError, match=re.escape(message)):
        await manager.update(store, {"voice": {"tts_api_base_url": ""}})
    assert manager.to_view() == view
    assert json.loads(await store.get_kv(SETTINGS_KV_KEY) or "null") == voice


async def test_settings_persists_validated_changes_and_notifies_each_listener(
    settings: Settings, store: StateStore, caplog: pytest.LogCaptureFixture
) -> None:
    settings.discord_bot_token = "fixture-original-token"
    fresh_settings = settings.model_copy()
    manager = RuntimeSettingsManager(settings)
    calls = []

    async def broken_listener(changed: set[str]) -> None:
        changed.clear()
        raise RuntimeError("fixture-sensitive-message")

    async def record(changed: set[str]) -> None:
        calls.append((changed, settings.tts_default_mode, await store.get_kv(SETTINGS_KV_KEY)))

    manager.add_change_listener(broken_listener)
    manager.add_change_listener(record)
    payload = {
        "channels": {"discord": {"enabled": True, "bot_token": "fixture-new-token"}},
        "voice": {"tts_default_mode": "on"},
        "muse": {"watch_interval_sec": 2.5, "interject_enabled": False},
        "update": {"repo": "owner-2/Repo_name.v2"},
    }
    view, changed = await manager.update(store, payload)
    assert changed == ["discord", "muse", "update", "voice"]
    assert settings.discord_enabled and settings.tts_default_mode is VoiceMode.ON
    assert "RuntimeError" in caplog.text and "fixture-sensitive-message" not in caplog.text
    assert len(calls) == 1
    sections, mode, saved = calls[0]
    assert sections == set(changed) and mode is VoiceMode.ON
    assert json.loads(saved) == {
        "discord_enabled": True,
        "discord_bot_token": "fixture-new-token",
        "muse_interject_enabled": False,
        "tts_default_mode": "on",
        "update_check_repo": "owner-2/Repo_name.v2",
    }
    assert await manager.update(store, payload) == (view, [])
    assert len(calls) == 1

    reopened = StateStore(store.db_path)
    await reopened.initialize(read_only=True)
    try:
        assert await RuntimeSettingsManager(fresh_settings).load_from_store(reopened) == view
    finally:
        await reopened.close()
    assert fresh_settings.discord_bot_token == "fixture-new-token"
    assert fresh_settings.tts_default_mode is VoiceMode.ON
    assert fresh_settings.muse_interject_enabled is False


async def test_settings_reset_restores_startup_values_by_section_and_globally(
    settings: Settings, store: StateStore
) -> None:
    settings.feishu_domain = "lark"
    settings.feishu_app_secret = "fixture-env-lark-secret"
    settings.tts_voice = "fixture-env-voice"
    manager = RuntimeSettingsManager(settings)
    before = manager.to_view()
    events: list[set[str]] = []

    async def listener(changed: set[str]) -> None:
        events.append(changed)

    manager.add_change_listener(listener)
    await asyncio.gather(
        manager.update(store, {"channels": {"feishu": {"domain": "feishu", "app_secret": ""}}}),
        manager.update(store, {"voice": {"tts_voice": "fixture-runtime-voice"}}),
    )
    with pytest.raises(ValueError, match="区段"):
        await manager.reset_to_env(store, section="unknown")
    partial, changed = await manager.reset_to_env(store, section="feishu")
    assert changed == ["feishu"] and partial["source"] == "runtime"
    assert partial["channels"]["feishu"] == before["channels"]["feishu"]
    assert settings.feishu_app_secret == "fixture-env-lark-secret"
    assert settings.tts_voice == "fixture-runtime-voice"
    assert json.loads(await store.get_kv(SETTINGS_KV_KEY) or "{}") == {
        "tts_voice": "fixture-runtime-voice"
    }
    assert await manager.reset_to_env(store) == (before, ["voice"])
    assert settings.tts_voice == "fixture-env-voice"
    assert json.loads(await store.get_kv(SETTINGS_KV_KEY) or "null") == {}
    assert events == [{"feishu"}, {"voice"}, {"feishu"}, {"voice"}]


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("qq", "mode", "polling"),
        ("qq_bot", "mode", "reverse"),
        ("qq_bot", "enabled", "true"),
        ("telegram", "parse_mode", "Markdown"),
        ("discord", "bot_token", None),
        ("feishu", "mode", "websocket"),
        ("feishu", "domain", "global"),
        ("voice", "tts_default_mode", "always"),
        ("voice", "tts_provider", "unsupported"),
        ("voice", "clear_tts_api_key", "true"),
        ("voice", "tts_api_base_url", "ftp://example.com/speech"),
        ("voice", "tts_api_base_url", "https:///speech"),
        ("voice", "tts_api_base_url", "https://tts.example/speech "),
        ("voice", "tts_api_base_url", "https://tts.example/speech#"),
        ("voice", "tts_api_base_url", "https://tts.example:65536/speech"),
        ("voice", "tts_custom_headers", '[["X-Key", "key"]]'),
        ("voice", "tts_custom_headers", '{"X-Key":{"nested":"key"}}'),
        ("voice", "tts_custom_headers", r'{"X-Key\u0000":"secret"}'),
        ("voice", "tts_custom_headers", r'{"X-Key":"secret\r\nX-Injection"}'),
        ("voice", "tts_custom_body", '["{{text}}"]'),
        ("voice", "tts_custom_body", '{"voice":'),
        ("muse", "watch_interval_sec", 0.49),
        ("muse", "watch_interval_sec", float("nan")),
        ("muse", "reply_timeout_sec", 901),
        ("muse", "reply_quiet_sec", 0.1),
        ("muse", "media_quiet_sec", 121),
        ("muse", "interject_enabled", "false"),
        ("acp", "default_mode", "remote"),
        ("acp", "approval_mode", "yes"),
        ("acp", "compact_threshold_chars", 19999),
        ("acp", "compact_threshold_chars", 2000001),
        ("acp", "warm_pool_size", -1),
        ("acp", "warm_pool_size", 11),
        ("acp", "warm_pool_size", 1.5),
        ("acp", "warm_pool_size", True),
        ("update", "repo", "https://github.com/owner/repo"),
        ("update", "repo", "owner/repo/extra"),
        ("update", "repo", "owner/repo\n"),
    ],
)
async def test_settings_invalid_patch_is_atomic(
    settings: Settings, store: StateStore, section: str, key: str, value: Any
) -> None:
    manager = RuntimeSettingsManager(settings)
    before = manager.to_view()
    payload = _payload(section, {key: value})
    payload.setdefault("voice", {})["tts_rate"] = "+10%"
    with pytest.raises(ValueError, match=re.escape(f"{section}.{key}")):
        await manager.update(store, payload)
    assert manager.to_view() == before
    assert await store.get_kv(SETTINGS_KV_KEY) is None


@pytest.mark.parametrize("invalid_url", ["https://bot", "wss://", "ws://bot:65536", "ws:// bot"])
async def test_settings_validates_onebot_url_when_entering_enabled_forward_mode(
    settings: Settings, store: StateStore, invalid_url: str
) -> None:
    manager = RuntimeSettingsManager(settings)
    await manager.update(store, _payload("qq", {"mode": "forward", "forward_ws_url": invalid_url}))
    with pytest.raises(ValueError, match="ws:// 或 wss://"):
        await manager.update(store, _payload("qq", {"enabled": True}))
    assert not settings.onebot_enabled and settings.onebot_forward_ws_url == invalid_url
    view, changed = await manager.update(
        store, _payload("qq", {"enabled": True, "forward_ws_url": "wss://[::1]:8443/onebot"})
    )
    assert changed == ["qq"] and view["channels"]["qq"]["enabled"]
    await manager.update(store, _payload("qq", {"mode": "reverse", "forward_ws_url": invalid_url}))
    assert settings.onebot_enabled and settings.onebot_mode == "reverse"


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.4.0", (0, 4, 0)),
        (" V0.5.0-rc1.1+build.2 ", (0, 5, 0)),
        ("1.10.3.2", (1, 10, 3, 2)),
        ("0.5", (0, 5)),
        ("release-next", (0, 0, 0)),
        ("v0.5beta", (0, 0, 0)),
    ],
)
def test_parse_semver(tag: str, expected: tuple[int, ...]) -> None:
    assert parse_semver(tag) == expected


@pytest.mark.parametrize(
    ("latest", "current", "expected"),
    [
        ("v0.5.0", "v0.4.0", True),
        ("0.5.0+build-1", "0.5.0-rc1", True),
        ("0.5.0-rc1", "0.5.0", False),
        ("v0.5", "0.5.0", False),
        ("0.5.0+build.2", "0.5.0+build.1", False),
        ("v0.4.0", "v0.5.0", False),
        ("v0.5.0.1", "0.5", True),
        ("invalid", "0.0.0-rc1", False),
    ],
)
def test_is_newer_version(latest: str, current: str, expected: bool) -> None:
    assert is_newer_version(latest, current) is expected


def _mock_github(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> list[dict[str, Any]]:
    clients: list[dict[str, Any]] = []
    client_type = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        clients.append(kwargs)
        return client_type(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(updater.httpx, "AsyncClient", client)
    return clients


@pytest.mark.parametrize(("tag", "has_update"), [("v0.5.0", True), ("v0.4.0", False)])
async def test_update_checker_reads_github_release(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tag: str, has_update: bool
) -> None:
    monkeypatch.setattr(updater, "__version__", "0.4.0")
    url = "https://api.github.com/repos/znc15/MuseConnect/releases/latest"
    release_url = f"https://github.com/znc15/MuseConnect/releases/tag/{tag}"

    def github(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and str(request.url) == url
        assert request.headers["Accept"] == "application/vnd.github+json"
        assert request.headers["User-Agent"] == "MuseConnect/0.4.0"
        return httpx.Response(
            200,
            json={
                "tag_name": tag,
                "name": "测试发布",
                "html_url": release_url,
                "published_at": "2026-12-08T12:00:00Z",
                "body": "更新" * 3200,
            },
        )

    clients = _mock_github(monkeypatch, github)
    proxy = ProxyManager(settings)
    with patch.object(proxy, "httpx_client_kwargs", wraps=proxy.httpx_client_kwargs) as resolve:
        result = await UpdateChecker(settings, proxy).check()
    resolve.assert_called_once_with("update_check", target_url=url, timeout=15.0)
    assert clients[0]["trust_env"] is False and clients[0]["timeout"] == 15.0
    assert (result.current_version, result.latest_version) == ("0.4.0", tag[1:])
    assert result.has_update is has_update and result.error is None
    assert (result.release_url, result.release_name) == (release_url, "测试发布")
    assert result.published_at == "2026-12-08T12:00:00Z"
    assert result.release_notes == "更新" * 3000


async def test_update_checker_reuses_cache_until_forced_expired_or_repo_changes(
    settings: Settings, store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(updater, "monotonic", lambda: now)
    repos = []

    def github(request: httpx.Request) -> httpx.Response:
        repos.append(request.url.path)
        return httpx.Response(200, json={"tag_name": "v0.5.0", "body": None})

    _mock_github(monkeypatch, github)
    checker = UpdateChecker(settings, ProxyManager(settings), cache_ttl_sec=30)
    first = await checker.check()
    assert first.release_notes == "" and first.error is None
    now += 29.0
    assert await checker.check() is first
    forced = await checker.check(force=True)
    assert forced is not first and await checker.check() is forced

    await RuntimeSettingsManager(settings).update(store, {"update": {"repo": "owner/repo"}})
    other_repo = await checker.check()
    assert other_repo is not forced and await checker.check() is other_repo
    now += 30.0
    assert await checker.check() is not other_repo
    assert (
        repos
        == ["/repos/znc15/MuseConnect/releases/latest"] * 2
        + ["/repos/owner/repo/releases/latest"] * 2
    )


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        (404, "仓库尚未发布 Release。"),
        (429, "检查更新失败：GitHub 返回 HTTP 429。"),
        (httpx.ConnectError("connection refused"), "检查更新失败：connection refused"),
        (httpx.ReadTimeout("request timed out"), "检查更新失败：request timed out"),
    ],
)
async def test_update_checker_reports_failures(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    failure: int | httpx.RequestError,
    detail: str,
) -> None:
    def github(_: httpx.Request) -> httpx.Response:
        if isinstance(failure, httpx.RequestError):
            raise failure
        return httpx.Response(failure)

    _mock_github(monkeypatch, github)
    result = await UpdateChecker(settings, ProxyManager(settings)).check()
    assert result.current_version == __version__ and result.error == detail
    assert not result.has_update and result.latest_version is None


async def test_update_checker_proxy_only_does_not_open_a_direct_client(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.proxy_only = True

    def github(_: httpx.Request) -> httpx.Response:
        pytest.fail("PROXY_ONLY must block before a client is created")

    clients = _mock_github(monkeypatch, github)
    result = await UpdateChecker(settings, ProxyManager(settings)).check()
    assert not result.has_update and result.current_version == __version__
    assert result.error == (
        "已开启「仅走代理」模式，但未为 update_check 配置有效代理地址，已拦截直连请求。"
    )
    assert not clients


@pytest.mark.parametrize("tools_available", [True, False])
def test_build_about_info(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tools_available: bool
) -> None:
    settings.update_check_repo = "owner-2/Repo_name.v2"
    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    started_at = now - timedelta(seconds=125.8 if tools_available else -10)
    monkeypatch.setattr(updater, "utc_now", lambda: now)

    def version(name: str) -> str:
        assert name == "muse-cli"
        if not tools_available:
            raise updater.metadata.PackageNotFoundError(name)
        return "0.3.25"

    monkeypatch.setattr(updater.metadata, "version", version)
    monkeypatch.setattr(updater.shutil, "which", lambda name: name if tools_available else None)
    channels = ChannelRegistry()
    channels.register(FakeChannel(ChannelType.QQ))
    feishu = FakeChannel(ChannelType.FEISHU)
    feishu.connected = False
    channels.register(feishu)

    about = UpdateChecker(settings, ProxyManager(settings)).build_about_info(
        started_at=started_at, channels=channels
    )
    assert (about.name, about.version, about.license) == ("MuseConnect", __version__, "MIT")
    assert about.python_version == sys.version.split()[0]
    assert about.muse_cli_version == ("0.3.25" if tools_available else "")
    assert about.ffmpeg_available is tools_available and about.mock_mode
    assert about.started_at == started_at
    assert about.uptime_seconds == (125 if tools_available else 0)
    assert about.enabled_channels == ["qq", "feishu"] and about.connected_channels == ["qq"]
    assert about.repo_url == "https://github.com/owner-2/Repo_name.v2"
    assert about.releases_url == f"{about.repo_url}/releases"


def test_push_env_routes_and_diagnostics_include_every_im(settings: Settings) -> None:
    route_ids = [
        "qq:private:123",
        "qq_bot:private:openid_1",
        "telegram:group:-100:topic:42",
        "feishu:group:oc_123",
        "dingtalk:group:cid_1",
        "discord:group:999",
    ]
    settings.proactive_push_routes = ",".join(route_ids)
    settings.proactive_push_targets = ",".join(IM_CHANNELS)
    settings.dingtalk_enabled = True
    settings.qq_bot_admin_users = "qq-bot-admin"
    manager = PushConfigManager(settings)
    assert manager.config.channels == list(IM_CHANNELS)
    assert [route.route_id for route in manager.config.routes] == route_ids
    assert manager.config.routes[2].thread_id == "42"

    channels = ChannelRegistry()
    channels.register(FakeChannel(ChannelType.QQ_BOT))
    diagnostics = manager.channel_diagnostics(channels)
    assert [item["channel"] for item in diagnostics[:2]] == ["qq", "telegram"]
    by_channel = {item["channel"]: item for item in diagnostics}
    assert set(by_channel) == set(IM_CHANNELS)
    assert by_channel["qq_bot"] == {
        "channel": "qq_bot",
        "enabled": True,
        "connected": True,
        "push_enabled": True,
        "resolved_targets_count": 2,
        "admin_count": 1,
        "route_count": 1,
        "warning": None,
    }
    assert by_channel["dingtalk"]["enabled"] and not by_channel["dingtalk"]["connected"]
    assert by_channel["dingtalk"]["resolved_targets_count"] == 0
    assert not by_channel["discord"]["enabled"]


def _router_for(
    settings: Settings, store: StateStore, channel: ChannelType
) -> tuple[MessageRouter, FakeChannel, FakeMuse]:
    registry = ChannelRegistry()
    adapter = FakeChannel(channel)
    adapter.edit_success = False
    registry.register(adapter)
    muse = FakeMuse()
    router = MessageRouter(settings, muse, store, registry)
    adapter.set_inbound_handler(router.handle_inbound)
    return router, adapter, muse


@pytest.mark.parametrize("channel", _NEW_CHANNELS)
async def test_router_reloads_new_channel_allowlists_and_relays_inbound_messages(
    settings: Settings, store: StateStore, channel: ChannelType
) -> None:
    settings.telegram_admin_users = "different-channel-admin"
    _, adapter, muse = _router_for(settings, store, channel)
    private = inbound("私聊问题", channel=channel, chat_id="member", user_id="member")
    await adapter.emit_inbound(private)
    assert not muse.sends and not adapter.sent

    await RuntimeSettingsManager(settings).update(
        store,
        _payload(
            channel, {"admin_users": "admin", "allowed_users": "member", "allowed_groups": "g1"}
        ),
    )
    group = inbound(
        "群聊问题", channel=channel, chat_id="g1", user_id="member", scope=ChatScope.GROUP
    )
    await adapter.emit_inbound(group)
    await adapter.emit_inbound(group.model_copy(update={"chat_id": "g2", "mentioned_bot": True}))
    await adapter.emit_inbound(
        private.model_copy(
            update={"chat_id": "different-channel-admin", "user_id": "different-channel-admin"}
        )
    )
    assert not muse.sends and not adapter.sent

    await adapter.emit_inbound(private)
    await adapter.emit_inbound(group.model_copy(update={"mentioned_bot": True}))
    await adapter.emit_inbound(private.model_copy(update={"chat_id": "admin", "user_id": "admin"}))
    session_ids = [session for _, session, _ in muse.sends]
    assert len(session_ids) == 3 and len(set(session_ids)) == 3 and session_ids[-1] is None
    assert any("正在查找资料" in text for _, _, text, _ in adapter.edits)
    assert [(item.channel, item.chat_id, item.scope, item.text) for item in adapter.sent] == [
        (channel, "member", ChatScope.PRIVATE, muse.reply_text),
        (channel, "g1", ChatScope.GROUP, muse.reply_text),
        (channel, "admin", ChatScope.PRIVATE, muse.reply_text),
    ]


@pytest.mark.parametrize("channel", _NEW_CHANNELS)
async def test_router_subscribes_and_pushes_to_new_im_channels(
    settings: Settings, store: StateStore, channel: ChannelType
) -> None:
    settings.proactive_push_targets = ""
    setattr(settings, f"{channel.value}_admin_users", "admin")
    setattr(settings, f"{channel.value}_allowed_users", "member, member")
    router, adapter, muse = _router_for(settings, store, channel)

    await adapter.emit_inbound(
        inbound("/push here", channel=channel, chat_id="member", user_id="member")
    )
    assert "仅供管理员" in adapter.sent[-1].text and not router.push_manager.config.routes
    await adapter.emit_inbound(
        inbound(
            "/push here 团队", channel=channel, chat_id="g1", user_id="admin", scope=ChatScope.GROUP
        )
    )
    assert "已订阅当前聊天：团队" in adapter.sent[-1].text
    config = await PushConfigManager(settings).load_from_store(store)
    assert config.channels == [channel.value]
    route = config.routes[0]
    assert (route.route_id, route.label) == (f"{channel.value}:group:g1", "团队")

    adapter.sent.clear()
    await router.handle_proactive_message(MuseMessage(seq=35, text="主动提醒"))
    assert [(item.chat_id, item.scope, item.text) for item in adapter.sent] == [
        ("g1", ChatScope.GROUP, "主动提醒"),
        ("admin", ChatScope.PRIVATE, "主动提醒"),
    ]
    binding = SessionBinding(
        conversation_key=route.route_id,
        channel=route.channel,
        chat_id=route.chat_id,
        scope=route.scope,
        muse_session_id="side-a",
    )
    long_reply = "续" * 2001
    await router.handle_bound_session_message(
        binding, MuseMessage(text=long_reply, session_id="side-a")
    )
    assert [(item.chat_id, item.text) for item in adapter.sent[2:]] == [("g1", long_reply)]

    await router.push_manager.update(store, {"include_admins": False, "routes": []})
    fallback = router.push_manager.resolve_targets(router.channels)
    assert [(target["chat_id"], target["source"]) for target in fallback] == [
        ("member", "allowed_fallback")
    ]
    await router.push_manager.update(store, {"channels": []})
    approval = muse.enqueue_approval("需要确认", "检查操作")
    await router.handle_approval_event(approval)
    await router.handle_auth_error("Fixture Cookie expired")
    assert adapter.prompts == [("admin", approval.approval_id, ChatScope.PRIVATE)]
    assert adapter.sent[-1].chat_id == "admin" and "Cookie" in adapter.sent[-1].text
