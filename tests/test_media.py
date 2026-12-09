from __future__ import annotations

import asyncio
import base64
import json
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp import ClientResponseError

from muse_connect.config import Settings
from muse_connect.media import audio, stt, tts
from muse_connect.models import VoiceMode
from muse_connect.proxy import ProxyManager, ProxyRequiredError


def _settings(tmp_path: Path, **values) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "MUSE_CONNECT_DATA_DIR": tmp_path,
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "MUSE_PROXY": "",
            "STT_API_BASE_URL": "https://speech.example/v1///",
            "STT_API_KEY": "test-key",
            "STT_MODEL": "test-whisper",
            "STT_LANGUAGE": "zh",
            "TTS_PROVIDER": "edge",
            "TTS_API_BASE_URL": "",
            "TTS_API_KEY": "",
            "TTS_MODEL": "",
            "TTS_LANGUAGE": "",
            "TTS_VOICE": "zh-CN-XiaoxiaoNeural",
            "TTS_RATE": "+15%",
            "TTS_PROXY": "",
            **values,
        },
    )


def _mock_http(monkeypatch, handler):
    real_client = httpx.AsyncClient
    factory = Mock(
        side_effect=lambda **kwargs: real_client(
            transport=httpx.MockTransport(handler),
            trust_env=False,
            timeout=kwargs["timeout"],
        )
    )
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return factory


async def _multipart(request: httpx.Request) -> dict:
    body = await request.aread()
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + body
    )
    return {
        part.get_param("name", header="content-disposition"): part for part in message.iter_parts()
    }


@pytest.mark.parametrize(
    ("ext", "codec_args"),
    [
        ("ogg", ("-c:a", "libopus", "-b:a", "32k")),
        ("wav", ("-ar", "16000", "-ac", "1")),
        ("mp3", ("-c:a", "libmp3lame", "-q:a", "4")),
    ],
)
async def test_convert_audio_uses_platform_codec(tmp_path, monkeypatch, ext, codec_args):
    which = Mock(return_value=r"C:\bin\ffmpeg.exe")
    monkeypatch.setattr(audio.shutil, "which", which)
    process = Mock(returncode=0, communicate=AsyncMock(return_value=(None, b"")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)

    src = tmp_path / "voice.amr"
    directory = tmp_path / "converted"
    result = await audio.convert_audio(src, ext, output_dir=directory)

    assert result == directory / f"voice.{ext}"
    assert directory.is_dir()
    which.assert_called_once_with("ffmpeg")
    spawn.assert_awaited_once_with(
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-vn",
        *codec_args,
        str(result),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    process.communicate.assert_awaited_once()


async def test_convert_audio_already_in_format_short_circuits(tmp_path, monkeypatch):
    which = Mock(return_value=None)
    monkeypatch.setattr(audio.shutil, "which", which)
    src = tmp_path / "voice.MP3"
    assert await audio.convert_audio(src, ".mp3", output_dir=tmp_path / "elsewhere") == src
    which.assert_not_called()


async def test_convert_audio_reports_missing_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(audio.shutil, "which", lambda _: None)
    assert audio.ffmpeg_available() is False
    with pytest.raises(RuntimeError, match="ffmpeg is required to convert voice.amr to wav"):
        await audio.convert_audio(tmp_path / "voice.amr", "wav")


async def test_convert_audio_surfaces_ffmpeg_stderr(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "ffmpeg_available", lambda: True)
    process = Mock(returncode=1, communicate=AsyncMock(return_value=(None, b"Unknown audio codec")))
    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(RuntimeError, match=r"voice\.slk to wav \(exit 1\): Unknown audio codec"):
        await audio.convert_audio(tmp_path / "voice.slk", "wav")


async def test_convert_audio_cancellation_reaps_ffmpeg(tmp_path, monkeypatch):
    entered = asyncio.Event()

    async def communicate():
        if not entered.is_set():
            entered.set()
            await asyncio.Future()
        return None, b""

    process = Mock(communicate=AsyncMock(side_effect=communicate))
    monkeypatch.setattr(audio, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    task = asyncio.create_task(audio.convert_audio(tmp_path / "voice.amr", "wav"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    process.kill.assert_called_once()
    assert process.communicate.await_count == 2


@pytest.mark.parametrize("missing", ["STT_API_BASE_URL", "STT_API_KEY"])
async def test_unconfigured_stt_fails_before_opening_audio_or_http(tmp_path, monkeypatch, missing):
    client_factory = Mock()
    monkeypatch.setattr(stt.httpx, "AsyncClient", client_factory)
    client = stt.STTClient(_settings(tmp_path, **{missing: "  "}))
    assert client.is_configured() is False
    with pytest.raises(RuntimeError, match="STT is not configured"):
        await client.transcribe(tmp_path / "missing.wav")
    client_factory.assert_not_called()


async def test_stt_sends_authenticated_multipart_and_proxy(tmp_path, monkeypatch):
    src = tmp_path / "voice.wav"
    src.write_bytes(b"wave-data")

    async def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://speech.example/v1/audio/transcriptions"
        assert request.headers["authorization"] == "Bearer test-key"
        fields = await _multipart(request)
        assert set(fields) == {"file", "model", "language"}
        assert fields["file"].get_filename() == "voice.wav"
        assert fields["file"].get_payload(decode=True) == b"wave-data"
        assert fields["model"].get_content() == "test-whisper"
        assert fields["language"].get_content() == "zh"
        return httpx.Response(200, json={"text": "  你好，Muse！\n"})

    proxy = "http://proxy.example:8080"
    factory = _mock_http(monkeypatch, respond)
    client = stt.STTClient(_settings(tmp_path, MUSE_PROXY=proxy))
    assert client.is_configured() is True
    assert await client.transcribe(src) == "你好，Muse！"
    factory.assert_called_once_with(proxy=proxy, timeout=60.0, trust_env=False, follow_redirects=False)


async def test_stt_accepts_plain_text_and_omits_blank_language(tmp_path, monkeypatch):
    src = tmp_path / "voice.ogg"
    src.write_bytes(b"ogg-data")

    async def respond(request):
        fields = await _multipart(request)
        assert set(fields) == {"file", "model"}
        return httpx.Response(200, text="\n  plain transcript  \n")

    _mock_http(monkeypatch, respond)
    assert (
        await stt.STTClient(_settings(tmp_path, STT_LANGUAGE="")).transcribe(src)
        == "plain transcript"
    )


@pytest.mark.parametrize("extension", [".amr", ".silk", ".SLK"])
async def test_stt_converts_qq_voice_in_a_temporary_directory(tmp_path, monkeypatch, extension):
    src = tmp_path / f"voice{extension}"
    src.write_bytes(b"qq-audio")
    outputs = []

    async def convert(path, ext, *, output_dir):
        assert path == src and ext == "wav"
        converted = output_dir / "voice.wav"
        outputs.append(converted)
        converted.write_bytes(b"mono-wave")
        return converted

    async def respond(request):
        attachment = (await _multipart(request))["file"]
        assert attachment.get_filename() == "voice.wav"
        assert attachment.get_payload(decode=True) == b"mono-wave"
        return httpx.Response(200, json={"text": "converted"})

    monkeypatch.setattr(stt, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(stt, "convert_audio", convert)
    _mock_http(monkeypatch, respond)
    assert await stt.STTClient(_settings(tmp_path)).transcribe(src) == "converted"
    assert len(outputs) == 1 and not outputs[0].exists()
    assert src.read_bytes() == b"qq-audio"


@pytest.mark.parametrize("has_ffmpeg", [True, False])
async def test_stt_tries_the_original_if_conversion_is_unavailable(
    tmp_path, monkeypatch, has_ffmpeg
):
    src = tmp_path / "voice.silk"
    src.write_bytes(b"silk-data")
    convert = AsyncMock(side_effect=RuntimeError("SILK decoder unavailable"))
    monkeypatch.setattr(stt, "ffmpeg_available", lambda: has_ffmpeg)
    monkeypatch.setattr(stt, "convert_audio", convert)

    async def respond(request):
        attachment = (await _multipart(request))["file"]
        assert attachment.get_filename() == "voice.silk"
        assert attachment.get_payload(decode=True) == b"silk-data"
        return httpx.Response(200, json={"text": "silk transcript"})

    _mock_http(monkeypatch, respond)
    assert await stt.STTClient(_settings(tmp_path)).transcribe(src) == "silk transcript"
    assert convert.await_count == int(has_ffmpeg)


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(401, json={"error": "Unauthorized"}), httpx.HTTPStatusError),
        (httpx.Response(200, json={"error": "No transcript"}), RuntimeError),
    ],
)
async def test_stt_surfaces_provider_errors(tmp_path, monkeypatch, response, error):
    src = tmp_path / "voice.wav"
    src.write_bytes(b"wave-data")
    _mock_http(monkeypatch, lambda _: response)
    with pytest.raises(error):
        await stt.STTClient(_settings(tmp_path)).transcribe(src)


@pytest.fixture
def edge_communicate(monkeypatch):
    async def save(path):
        Path(path).write_bytes(b"edge-mp3")

    communicate = Mock(return_value=Mock(save=AsyncMock(side_effect=save)))
    monkeypatch.setattr(tts.edge_tts, "Communicate", communicate)
    return communicate


async def test_tts_reads_clean_text_and_uses_voice_rate_and_proxy(tmp_path, edge_communicate):
    text = (
        "# Summary\n**Hello**, [guide](https://docs.example/a_(b)).\n"
        "- Use `muse_connect`.\n> Keep snake_case.\n"
        "```python\nprint(123)\n```\nhttps://example.org/page"
    )
    out_dir = tmp_path / "speech"
    proxy = "http://proxy.example:8080"
    result = await tts.TTSClient(_settings(tmp_path, MUSE_PROXY=proxy)).synthesize(
        text,
        out_dir,
        voice="en-US-JennyNeural",
    )
    edge_communicate.assert_called_once_with(
        "Summary Hello, guide. Use muse_connect. Keep snake_case.",
        voice="en-US-JennyNeural",
        rate="+15%",
        proxy=proxy,
    )
    edge_communicate.return_value.save.assert_awaited_once_with(str(result))
    assert result.parent == out_dir and result.suffix == ".mp3"
    assert result.read_bytes() == b"edge-mp3"


@pytest.mark.parametrize("has_ffmpeg", [True, False])
async def test_tts_ogg_conversion_or_mp3_fallback(
    tmp_path, monkeypatch, edge_communicate, has_ffmpeg
):
    async def convert(path, ext):
        assert path.read_bytes() == b"edge-mp3" and ext == "ogg"
        output = path.with_suffix(".ogg")
        output.write_bytes(b"ogg-opus")
        return output

    conversion = AsyncMock(side_effect=convert)
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: has_ffmpeg)
    monkeypatch.setattr(tts, "convert_audio", conversion)
    result = await tts.TTSClient(_settings(tmp_path)).synthesize("语音测试", tmp_path, fmt="ogg")
    edge_communicate.assert_called_once_with(
        "语音测试", voice="zh-CN-XiaoxiaoNeural", rate="+15%", proxy=""
    )

    if has_ffmpeg:
        assert result.suffix == ".ogg" and result.read_bytes() == b"ogg-opus"
        conversion.assert_awaited_once_with(result.with_suffix(".mp3"), "ogg")
        assert not result.with_suffix(".mp3").exists()
    else:
        assert result.suffix == ".mp3" and result.read_bytes() == b"edge-mp3"
        conversion.assert_not_awaited()


async def test_tts_truncates_long_speech_and_announces_it(tmp_path, edge_communicate):
    await tts.TTSClient(_settings(tmp_path)).synthesize("这是一段很长的回复。" * 250, tmp_path)
    (spoken,), _ = edge_communicate.call_args
    assert 1100 < len(spoken) <= 1200
    assert spoken.endswith("…（后续内容已省略）")


async def test_tts_rejects_empty_speech_before_contacting_provider(tmp_path, edge_communicate):
    with pytest.raises(ValueError, match="No speakable text"):
        await tts.TTSClient(_settings(tmp_path)).synthesize("<https://example.org/>", tmp_path)
    edge_communicate.assert_not_called()


def test_tts_keeps_edge_defaults():
    settings = Settings.model_construct()
    assert (
        settings.tts_provider,
        settings.tts_voice,
        settings.tts_rate,
        settings.tts_default_mode,
    ) == ("edge", "zh-CN-XiaoxiaoNeural", "+0%", VoiceMode.AUTO)
    assert tuple(tts.TTS_PROVIDERS) == tts.SUPPORTED_TTS_PROVIDERS
    assert settings.tts_cartesia_version == "2026-08-14"
    assert tts.TTSClient(settings).is_configured()
    assert tts.TTSClient(settings).effective_model() == ""


async def test_tts_registry_resolves_current_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(tts, "TTS_PROVIDERS", tts.TTS_PROVIDERS.copy())

    @tts.register_tts_provider
    class TestProvider(tts.TTSProvider):
        name = "test-provider"
        label = "Test"
        default_model = "test-model"

        async def write_audio(self, text, output, *, voice):
            output.write_bytes(f"{voice}: {text}".encode())
            return output

    settings = _settings(tmp_path, TTS_PROVIDER=" ")
    client = tts.TTSClient(settings)
    assert client.provider_name() == "edge"
    settings.tts_provider = " TEST-PROVIDER "
    assert client.is_configured() and client.effective_model() == "test-model"
    result = await client.synthesize("**Hello**", tmp_path, voice="test-voice")
    assert result.read_bytes() == b"test-voice: Hello"


@pytest.mark.parametrize(
    ("base", "endpoint", "language", "version"),
    [
        ("", "https://api.cartesia.ai/tts/bytes", "", ""),
        (
            "https://tts.example/service/",
            "https://tts.example/service/tts/bytes",
            " zh ",
            " fixture-version ",
        ),
        ("https://tts.example/tts/bytes", "https://tts.example/tts/bytes", " en ", ""),
    ],
)
async def test_cartesia_sends_bytes_request_and_converts_to_ogg(
    tmp_path,
    monkeypatch,
    base,
    endpoint,
    language,
    version,
):
    def respond(request):
        assert request.method == "POST" and str(request.url) == endpoint
        assert request.headers["authorization"] == "Bearer test-cartesia-key"
        assert request.headers["cartesia-version"] == (version.strip() or "2026-08-14")
        assert request.headers["content-type"] == "application/json"
        body = {
            "model_id": "sonic-3.6",
            "transcript": "你好",
            "voice": {"mode": "id", "id": "test-voice"},
            "output_format": {"container": "mp3", "sample_rate": 44100, "bit_rate": 128000},
        }
        if language:
            body["language"] = language.strip()
        assert json.loads(request.content) == body
        return httpx.Response(200, content=b"ID3cartesia")

    async def convert(path, fmt):
        assert path.suffix == ".mp3" and path.read_bytes() == b"ID3cartesia"
        assert fmt == "ogg"
        result = path.with_suffix(".ogg")
        result.write_bytes(b"OggSconverted")
        return result

    factory = _mock_http(monkeypatch, respond)
    conversion = AsyncMock(side_effect=convert)
    monkeypatch.setattr(tts, "convert_audio", conversion)
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: True)
    proxy = "http://tts-proxy.example:8080"
    settings = _settings(
        tmp_path,
        TTS_PROVIDER=" CARTESIA ",
        TTS_API_BASE_URL=base,
        TTS_API_KEY="test-cartesia-key",
        TTS_LANGUAGE=language,
        TTS_CARTESIA_VERSION=version,
        TTS_PROXY=proxy,
        MUSE_PROXY="http://default-proxy.example:8080",
    )
    manager = ProxyManager(settings)
    kwargs = Mock(wraps=manager.httpx_client_kwargs)
    monkeypatch.setattr(manager, "httpx_client_kwargs", kwargs)
    client = tts.TTSClient(settings, proxy_manager=manager)
    assert client.provider_name() == "cartesia"
    assert client.effective_model() == "sonic-3.6" and client.is_configured()
    out_dir = tmp_path / "speech"
    result = await client.synthesize("**你好**", out_dir, voice="test-voice", fmt="OGG")
    kwargs.assert_called_once_with("tts", target_url=endpoint, timeout=60.0)
    factory.assert_called_once_with(
        proxy=proxy, timeout=60.0, trust_env=False, follow_redirects=False
    )
    conversion.assert_awaited_once_with(result.with_suffix(".mp3"), "ogg")
    assert result.read_bytes() == b"OggSconverted" and list(out_dir.iterdir()) == [result]


async def test_cartesia_without_key_uses_edge_only_in_non_strict_mode(
    tmp_path,
    monkeypatch,
    edge_communicate,
    caplog,
):
    factory = Mock()
    monkeypatch.setattr(tts.httpx, "AsyncClient", factory)
    client = tts.TTSClient(
        _settings(tmp_path, TTS_PROVIDER="cartesia", TTS_API_KEY=" ", TTS_VOICE="cartesia-voice-id")
    )
    assert not client.is_configured()
    with pytest.raises(tts.TTSConfigError, match="请先配置 Cartesia API Key。") as exc:
        await client.synthesize("你好", tmp_path, strict=True)
    assert exc.value.provider == "cartesia" and not exc.value.auth_failed
    edge_communicate.assert_not_called()
    result = await client.synthesize("你好", tmp_path)
    edge_communicate.assert_called_once_with(
        "你好", voice="zh-CN-XiaoxiaoNeural", rate="+15%", proxy=""
    )
    assert result.read_bytes() == b"edge-mp3"
    assert "改用 Edge TTS" in caplog.text
    factory.assert_not_called()


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("provider", ["cartesia", "openai", "elevenlabs", "custom"])
async def test_http_tts_auth_errors_are_structured_and_never_fall_back(
    tmp_path,
    monkeypatch,
    edge_communicate,
    provider,
    status,
):
    key = "fixture-secret-key"
    _mock_http(monkeypatch, lambda _: httpx.Response(status, json={"error": key}))
    client = tts.TTSClient(
        _settings(
            tmp_path,
            TTS_PROVIDER=provider,
            TTS_API_KEY=key,
            TTS_VOICE="test-voice",
            TTS_API_BASE_URL="https://tts.example/generate" if provider == "custom" else "",
        )
    )
    assert client.is_configured()
    with pytest.raises(tts.TTSAuthError) as error:
        await client.synthesize("你好", tmp_path)
    exc = error.value
    assert (exc.provider, exc.status_code, exc.auth_failed) == (provider, status, True)
    assert key not in str(exc) and f"HTTP {status}" in str(exc)
    if provider == "cartesia":
        assert (
            str(exc)
            == f"Cartesia API Key 无效或已失效（HTTP {status}），请在系统设置更新 TTS API Key。"
        )
    edge_communicate.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("status", [307, 429, 200])
async def test_http_tts_rejects_redirect_upstream_failure_and_empty_audio(
    tmp_path, monkeypatch, status
):
    factory = _mock_http(
        monkeypatch,
        lambda _: httpx.Response(
            status,
            headers={"Location": "http://localhost:80"},
            content=b"echoed-key" if status != 200 else b"",
        ),
    )
    client = tts.TTSClient(_settings(tmp_path, TTS_PROVIDER="cartesia", TTS_API_KEY="echoed-key"))
    with pytest.raises(tts.TTSError) as error:
        await client.synthesize("你好", tmp_path)
    assert error.value.status_code == status and not error.value.auth_failed
    assert "echoed-key" not in str(error.value)
    assert factory.call_args.kwargs["follow_redirects"] is False
    assert not list(tmp_path.iterdir())


async def test_openai_compatible_json_error_is_not_saved_as_an_mp3(tmp_path, monkeypatch):
    _mock_http(monkeypatch, lambda _: httpx.Response(200, json={"error": "fixture-secret"}))
    settings = _settings(tmp_path, TTS_PROVIDER="openai", TTS_API_BASE_URL="http://localhost")
    with pytest.raises(tts.TTSError, match="JSON") as error:
        await tts.TTSClient(settings).synthesize("Test", tmp_path)
    assert "fixture-secret" not in str(error.value) and not list(tmp_path.iterdir())


async def test_edge_auth_error_removes_partial_save_without_exposing_upstream_detail(
    tmp_path,
    edge_communicate,
):
    async def save(path):
        Path(path).write_bytes(b"partial")
        raise ClientResponseError(None, (), status=403, message="fixture-secret")

    edge_communicate.return_value.save.side_effect = save
    with pytest.raises(tts.TTSAuthError) as error:
        await tts.TTSClient(_settings(tmp_path)).synthesize("Test", tmp_path)
    assert (error.value.provider, error.value.status_code, error.value.auth_failed) == (
        "edge",
        403,
        True,
    )
    assert "fixture-secret" not in str(error.value) and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("provider", "key", "url"),
    [
        ("edge", "", ""),
        ("cartesia", "", ""),  # The missing-key Edge fallback uses the same policy.
        ("cartesia", "fixture-key", ""),
        ("openai", "fixture-key", ""),
        ("elevenlabs", "fixture-key", ""),
        ("custom", "", "https://tts.example/generate"),
    ],
)
async def test_tts_proxy_only_blocks_before_connection(
    tmp_path,
    monkeypatch,
    edge_communicate,
    provider,
    key,
    url,
):
    factory = Mock()
    monkeypatch.setattr(tts.httpx, "AsyncClient", factory)
    client = tts.TTSClient(
        _settings(
            tmp_path,
            TTS_PROVIDER=provider,
            TTS_API_KEY=key,
            TTS_API_BASE_URL=url,
            PROXY_ENABLED=True,
            PROXY_ONLY=True,
        )
    )
    with pytest.raises(ProxyRequiredError, match="tts"):
        await client.synthesize("你好", tmp_path)
    factory.assert_not_called()
    edge_communicate.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("base", "url", "key", "model", "rate", "speed"),
    [
        ("", "https://api.openai.com/v1/audio/speech", "fixture-key", "", "+20%", 1.2),
        (
            "http://127.0.0.1:8880/v1/",
            "http://127.0.0.1:8880/v1/audio/speech",
            "",
            "kokoro",
            "-10%",
            0.9,
        ),
        (
            "http://127.0.0.1:8880/v1/audio/speech?style=soft",
            "http://127.0.0.1:8880/v1/audio/speech?style=soft",
            "",
            "kokoro",
            "1.25",
            1.25,
        ),
    ],
)
async def test_openai_speech_endpoint_and_keyless_local_compatibility(
    tmp_path,
    monkeypatch,
    base,
    url,
    key,
    model,
    rate,
    speed,
):
    def respond(request):
        assert request.method == "POST" and str(request.url) == url
        assert request.headers.get("authorization") == (f"Bearer {key}" if key else None)
        assert json.loads(request.content) == {
            "model": model or "tts-1",
            "input": "A test.",
            "voice": "alloy",
            "response_format": "mp3",
            "speed": speed,
        }
        return httpx.Response(200, content=b"test-openai-mp3")

    _mock_http(monkeypatch, respond)
    client = tts.TTSClient(
        _settings(
            tmp_path,
            TTS_PROVIDER="openai",
            TTS_API_BASE_URL=base,
            TTS_API_KEY=key,
            TTS_MODEL=model,
            TTS_RATE=rate,
            TTS_VOICE="",
            PROXY_ONLY=not key,  # Explicit loopback exceptions remain valid under PROXY_ONLY.
        )
    )
    assert client.is_configured() and client.effective_model() == (model or "tts-1")
    result = await client.synthesize("A test.", tmp_path)
    assert result.suffix == ".mp3" and result.read_bytes() == b"test-openai-mp3"


@pytest.mark.parametrize("base", ["", "https://api.openai.com/v1/audio/speech"])
async def test_official_openai_requires_a_key(tmp_path, monkeypatch, base):
    factory = Mock()
    monkeypatch.setattr(tts.httpx, "AsyncClient", factory)
    client = tts.TTSClient(_settings(tmp_path, TTS_PROVIDER="openai", TTS_API_BASE_URL=base))
    with pytest.raises(tts.TTSConfigError, match="OpenAI API Key"):
        await client.synthesize("A test.", tmp_path)
    factory.assert_not_called()


@pytest.mark.parametrize(
    ("rate", "speed"),
    [
        ("+0%", 1.0),
        ("slow", 1.0),
        ("", 1.0),
        ("NaN", 1.0),
        ("inf", 1.0),
        ("-90%", 0.25),
        ("5.0", 4.0),
    ],
)
def test_rate_to_speed_clamps_and_defaults(rate, speed):
    assert tts._rate_to_speed(rate) == speed


@pytest.mark.parametrize(
    ("base", "url"),
    [
        ("", "https://api.elevenlabs.io/v1/text-to-speech/voice%2Fid%20one"),
        ("https://speech.example/v1", "https://speech.example/v1/text-to-speech/voice%2Fid%20one"),
        (
            "https://speech.example/gateway/text-to-speech?output_format=mp3_44100_128",
            "https://speech.example/gateway/text-to-speech/voice%2Fid%20one?output_format=mp3_44100_128",
        ),
    ],
)
async def test_elevenlabs_sends_voice_id_header_and_language(tmp_path, monkeypatch, base, url):
    def respond(request):
        assert request.method == "POST" and str(request.url) == url
        assert request.headers["xi-api-key"] == "fixture-eleven-key"
        assert request.headers["accept"] == "audio/mpeg"
        assert json.loads(request.content) == {
            "text": "Test",
            "model_id": "eleven_multilingual_v2",
            "language_code": "en",
        }
        return httpx.Response(200, content=b"test-eleven-mp3")

    _mock_http(monkeypatch, respond)
    client = tts.TTSClient(
        _settings(
            tmp_path,
            TTS_PROVIDER="elevenlabs",
            TTS_API_BASE_URL=base,
            TTS_API_KEY="fixture-eleven-key",
            TTS_VOICE="voice/id one",
            TTS_LANGUAGE=" en ",
        )
    )
    result = await client.synthesize("Test", tmp_path)
    assert result.suffix == ".mp3" and result.read_bytes() == b"test-eleven-mp3"


@pytest.mark.parametrize(
    ("provider", "key", "voice", "message"),
    [
        ("cartesia", "test", "", "Cartesia 音色 ID"),
        ("elevenlabs", "", "voice", "ElevenLabs API Key"),
        ("elevenlabs", "test", "", "ElevenLabs 音色 ID"),
    ],
)
async def test_provider_validates_required_voice_and_key(
    tmp_path, monkeypatch, provider, key, voice, message
):
    factory = Mock()
    monkeypatch.setattr(tts.httpx, "AsyncClient", factory)
    with pytest.raises(tts.TTSConfigError, match=message):
        await tts.TTSClient(
            _settings(tmp_path, TTS_PROVIDER=provider, TTS_API_KEY=key, TTS_VOICE=voice)
        ).synthesize(
            "Test",
            tmp_path,
            strict=True,
        )
    factory.assert_not_called()


@pytest.mark.parametrize(("json_response", "fmt"), [(False, "ogg"), (True, "mp3")])
async def test_custom_tts_substitutes_templates_and_converts_wav(
    tmp_path, monkeypatch, json_response, fmt
):
    wav = b"RIFF\x04\x00\x00\x00WAVE"

    def respond(request):
        assert (
            request.method == "POST" and str(request.url) == "https://speech.example/generate?q=zh"
        )
        assert request.headers["content-type"] == "application/json"
        assert request.headers.get_list("authorization") == ["Token fixture-key"]
        assert request.headers["x-api-key"] == "fixture-key"
        assert request.headers["x-revision"] == "2"
        assert json.loads(request.content) == {
            "utterance": '他说 "{{voice}}"。 下一句',
            "params": [
                "voice-test",
                "1.2x",
                1.2,
                {"extra": "model-test/zh/+20%", "key": "fixture-key"},
            ],
        }
        if json_response:
            encoded = base64.b64encode(wav).decode()
            return httpx.Response(
                200, json={"data": {"audio_base64": f"data:audio/wav;base64,{encoded}"}}
            )
        return httpx.Response(
            200, content=wav, headers={"Content-Type": "application/octet-stream"}
        )

    async def convert(path, target):
        assert path.suffix == ".wav" and path.read_bytes() == wav and target == fmt
        output = path.with_suffix(f".{target}")
        output.write_bytes(b"converted-wav")
        return output

    _mock_http(monkeypatch, respond)
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(tts, "convert_audio", convert)
    client = tts.TTSClient(
        _settings(
            tmp_path,
            TTS_PROVIDER="custom",
            TTS_API_BASE_URL="https://speech.example/generate?q=zh",
            TTS_API_KEY="fixture-key",
            TTS_MODEL="model-test",
            TTS_LANGUAGE="zh",
            TTS_RATE="+20%",
            TTS_CUSTOM_HEADERS='{"aUtHoRiZaTiOn":"Token {{api_key}}","X-API-Key":"{{api_key}}","X-Revision":2}',
            TTS_CUSTOM_BODY='{"utterance":"{{text}}","params":["{{voice}}","{{speed}}x","{{speed}}",'
            '{"extra":"{{model}}/{{language}}/{{rate}}","key":"{{api_key}}"}]}',
        )
    )
    result = await client.synthesize(
        '他说 "{{voice}}"。\n下一句', tmp_path, voice="voice-test", fmt=fmt
    )
    assert result.suffix == f".{fmt}" and result.read_bytes() == b"converted-wav"
    assert list(tmp_path.iterdir()) == [result]


@pytest.mark.parametrize("location", [("audio",), ("audio_base64",), ("data",), ("data", "audio")])
async def test_custom_tts_accepts_base64_fields_and_retains_actual_format_without_ffmpeg(
    tmp_path,
    monkeypatch,
    location,
):
    def respond(request):
        assert request.headers["authorization"] == "Bearer fixture-key"
        assert json.loads(request.content) == {"text": "Test", "format": "mp3"}
        encoded = base64.b64encode(b"fLaCtest-audio").decode()
        payload = {location[-1]: encoded}
        if len(location) > 1:
            payload = {location[0]: payload}
        return httpx.Response(200, json=payload)

    _mock_http(monkeypatch, respond)
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: False)
    client = tts.TTSClient(
        _settings(
            tmp_path,
            TTS_PROVIDER="custom",
            TTS_API_BASE_URL="http://localhost/tts",
            TTS_API_KEY="fixture-key",
            TTS_VOICE="",
        )
    )
    result = await client.synthesize("Test", tmp_path)
    assert result.suffix == ".flac" and result.read_bytes() == b"fLaCtest-audio"


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"TTS_API_BASE_URL": "ftp://example.com/fixture-key"}, "tts_api_base_url"),
        ({"TTS_CUSTOM_HEADERS": '{"X-Key":"fixture-key\n"}'}, "tts_custom_headers"),
        (
            {
                "TTS_CUSTOM_HEADERS": '{"X-Key":"{{api_key}}"}',
                "TTS_API_KEY": "fixture-key\r\nextra",
            },
            "tts_custom_headers",
        ),
        ({"TTS_CUSTOM_BODY": '["fixture-key"]'}, "tts_custom_body"),
    ],
)
async def test_invalid_custom_tts_configuration_is_safe(tmp_path, monkeypatch, fields, message):
    factory = Mock()
    monkeypatch.setattr(tts.httpx, "AsyncClient", factory)
    settings = _settings(
        tmp_path, TTS_PROVIDER="custom", **({"TTS_API_BASE_URL": "https://speech.example"} | fields)
    )
    with pytest.raises(tts.TTSConfigError, match=message) as exc:
        await tts.TTSClient(settings).synthesize("Test", tmp_path)
    assert "fixture-key" not in str(exc.value)
    factory.assert_not_called()


async def test_custom_tts_rejects_json_without_valid_audio(tmp_path, monkeypatch):
    _mock_http(monkeypatch, lambda _: httpx.Response(200, json={"audio": "fixture-key!"}))
    settings = _settings(tmp_path, TTS_PROVIDER="custom", TTS_API_BASE_URL="https://speech.example")
    with pytest.raises(tts.TTSError, match="Base64") as exc:
        await tts.TTSClient(settings).synthesize("Test", tmp_path)
    assert "fixture-key" not in str(exc.value) and not list(tmp_path.iterdir())


@pytest.mark.parametrize("cancelled", [False, True])
async def test_tts_cleans_up_partial_transcode_on_failure_or_cancellation(
    tmp_path, monkeypatch, cancelled
):
    entered = asyncio.Event()

    async def convert(path, target):
        path.with_suffix(f".{target}").write_bytes(b"partial")
        entered.set()
        if cancelled:
            await asyncio.Future()
        raise RuntimeError("upstream included fixture-key and URLs in audio metadata")

    _mock_http(monkeypatch, lambda _: httpx.Response(200, content=b"ID3cartesia"))
    monkeypatch.setattr(tts, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(tts, "convert_audio", convert)
    client = tts.TTSClient(_settings(tmp_path, TTS_PROVIDER="cartesia", TTS_API_KEY="fixture-key"))
    prior = tmp_path / "tts-existing.mp3"
    prior.write_bytes(b"prior")
    task = asyncio.create_task(client.synthesize("Test", tmp_path, fmt="ogg"))
    await asyncio.wait_for(entered.wait(), 2)
    if cancelled:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(tts.TTSError, match="FFmpeg") as exc:
            await task
        assert "fixture-key" not in str(exc.value)
    assert list(tmp_path.iterdir()) == [prior] and prior.read_bytes() == b"prior"
