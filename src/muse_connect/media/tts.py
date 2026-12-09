"""Turn assistant text into platform-ready speech through a TTS provider."""

from __future__ import annotations

import base64
import json
import logging
import math
import re
from abc import ABC, abstractmethod
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import SplitResult, quote, urlsplit
from uuid import uuid4

import edge_tts
import httpx
from aiohttp import ClientError, ClientResponseError
from edge_tts.exceptions import EdgeTTSException

from muse_connect.config import DEFAULT_CARTESIA_VERSION, DEFAULT_TTS_VOICE, Settings
from muse_connect.media.audio import convert_audio, ffmpeg_available
from muse_connect.proxy import ProxyManager

SUPPORTED_TTS_PROVIDERS = ("edge", "cartesia", "openai", "elevenlabs", "custom")

_LOG = logging.getLogger(__name__)
_MAX_SPEECH_LENGTH = 1200
_URL = re.compile(r"(?:https?://|www\.)[^\s<>()\[\]（）。，；：！？、]+", re.IGNORECASE)
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HEADER_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_PLACEHOLDER = re.compile(r"\{\{(text|voice|model|language|rate|speed|api_key)\}\}")
_AUDIO_SUFFIXES = {
    "audio/wav": ".wav",
    "audio/wave": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "application/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
}


class TTSError(RuntimeError):
    """A TTS failure with a user-safe message and optional upstream status."""

    auth_failed: bool = False

    def __init__(self, message: str, *, provider: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.provider: str = provider
        self.status_code: int | None = status_code


class TTSAuthError(TTSError):
    auth_failed = True


class TTSConfigError(TTSError):
    pass


def _speech_text(text: str) -> str:
    text = re.sub(r"(?ms)^[ \t]*(```|~~~)[^\n]*\n.*?^[ \t]*\1[^\n]*", " ", text)
    text = re.sub(r"!?\[([^\]\n]+)\]\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)", r"\1", text)
    text = re.sub(r"<https?://[^>\s]+>", "", text, flags=re.IGNORECASE)
    text = _URL.sub(lambda match: match[0][len(match[0].rstrip(".,!?;:")) :], text)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|>+[ \t]*|[-+*][ \t]+|\d+[.)][ \t]+)", "", text)
    text = re.sub(r"(\*\*|__|~~|\*|`+)(?=\S)(.+?)(?<=\S)\1", r"\2", text)
    text = re.sub(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)", r"\1", text)
    text = " ".join(text.split())

    if len(text) <= _MAX_SPEECH_LENGTH:
        return text
    note = "…（后续内容已省略）" if re.search(r"[\u4e00-\u9fff]", text) else "… Rest omitted."
    shortened = text[: _MAX_SPEECH_LENGTH - len(note)]
    boundary = max(shortened.rfind(char) for char in " .!?。！？；")
    if boundary >= len(shortened) * 0.85:
        shortened = shortened[: boundary + 1]
    return shortened.rstrip() + note


def _rate_to_speed(rate: str) -> float:
    rate = rate.strip()
    try:
        speed = 1 + float(rate[:-1]) / 100 if rate.endswith("%") else float(rate)
    except ValueError:
        return 1.0
    return max(0.25, min(4.0, speed)) if math.isfinite(speed) else 1.0


def validate_tts_url(raw: str, *, custom: bool = False) -> SplitResult:
    try:
        url = urlsplit(raw)
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and url.port != 0
            and not re.search(r"[\s\x00-\x1f\x7f#\\]", raw)
        ):
            return url
    except ValueError:
        pass
    prefix = "使用自定义 HTTP TTS 时，" if custom else ""
    raise ValueError(f"{prefix}voice.tts_api_base_url 须为有效的 http:// 或 https:// 地址。")


def _invalid_json_constant(_value: str) -> None:
    raise ValueError("Invalid JSON constant")


def _json_object(raw: str, field: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw, parse_constant=_invalid_json_constant)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise ValueError(f"voice.{field} 须为 JSON 对象。")
    return value


def parse_tts_custom_headers(raw: str, *, api_key: str = "{{api_key}}") -> dict[str, str]:
    headers = {}
    for name, value in _json_object(raw, "tts_custom_headers").items():
        if isinstance(value, str):
            header = value.replace("{{api_key}}", api_key)
        elif (
            value is None
            or isinstance(value, (bool, int))
            or (isinstance(value, float) and math.isfinite(value))
        ):
            header = json.dumps(value)
        else:
            header = None
        if header is None or not _HEADER_NAME.fullmatch(name) or _HEADER_CONTROL.search(header):
            raise ValueError("voice.tts_custom_headers 须使用有效的请求头名称和单行标量值。")
        headers[name] = header
    return headers


def parse_tts_custom_body(raw: str) -> dict[str, Any]:
    return _json_object(raw, "tts_custom_body")


def _substitute(value: Any, variables: dict[str, str | float]) -> Any:
    if isinstance(value, dict):
        return {key: _substitute(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, variables) for item in value]
    if isinstance(value, str):
        if value == "{{speed}}":
            return variables["speed"]
        return _PLACEHOLDER.sub(lambda match: str(variables[match[1]]), value)
    return value


def _endpoint(url: SplitResult, suffix: str) -> str:
    path = url.path.rstrip("/")
    return url._replace(path=path if path.endswith(suffix) else f"{path}{suffix}").geturl()


def _content_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").partition(";")[0].strip().lower()


def _audio_suffix(data: bytes, content_type: str) -> str:
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return ".wav"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith(b"fLaC"):
        return ".flac"
    if data.startswith(b"ID3"):
        return ".mp3"
    return _AUDIO_SUFFIXES.get(content_type, ".mp3")


class TTSProvider(ABC):
    name: str
    label: str
    default_model = ""

    def __init__(self, settings: Settings, proxy_manager: ProxyManager) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager

    def effective_model(self) -> str:
        return self._settings.tts_model.strip() or self.default_model

    def effective_voice(self, voice: str | None = None) -> str:
        return (voice or self._settings.tts_voice).strip()

    def is_configured(self) -> bool:
        return True

    @abstractmethod
    async def write_audio(self, text: str, output: Path, *, voice: str) -> Path:
        """Write to output (with the actual suffix) and return its path.

        A provider that changes the suffix owns cleanup until it returns the path.
        """

    def _status_error(self, status: int) -> TTSError:
        if status in (401, 403):
            return TTSAuthError(
                f"{self.label} API Key 无效或已失效（HTTP {status}），请在系统设置更新 TTS API Key。",
                provider=self.name,
                status_code=status,
            )
        return TTSError(
            f"{self.label} 语音合成请求失败（HTTP {status}）。",
            provider=self.name,
            status_code=status,
        )


TTS_PROVIDERS: dict[str, type[TTSProvider]] = {}
_Provider = TypeVar("_Provider", bound=TTSProvider)


def register_tts_provider(provider: type[_Provider]) -> type[_Provider]:
    TTS_PROVIDERS[provider.name] = provider
    return provider


@register_tts_provider
class EdgeTTSProvider(TTSProvider):
    name = "edge"
    label = "Edge TTS"

    def effective_model(self) -> str:
        return ""

    def effective_voice(self, voice: str | None = None) -> str:
        return voice or self._settings.tts_voice

    async def write_audio(self, text: str, output: Path, *, voice: str) -> Path:
        proxy = self._proxy_manager.resolve("tts", target_url="https://speech.platform.bing.com")
        try:
            communicator = edge_tts.Communicate(
                text,
                voice=voice,
                rate=self._settings.tts_rate,
                # An empty proxy bypasses aiohttp environment discovery; None does not.
                proxy=proxy or "",
            )
            output.parent.mkdir(parents=True, exist_ok=True)
            await communicator.save(str(output))
        except ClientResponseError as exc:
            if exc.status in (401, 403):
                raise TTSAuthError(
                    f"Edge TTS 上游鉴权失败（HTTP {exc.status}）。",
                    provider=self.name,
                    status_code=exc.status,
                ) from None
            raise self._status_error(exc.status) from None
        except (ClientError, TimeoutError):
            raise TTSError(
                "Edge TTS 连接失败，请检查网络和 TTS 代理。", provider=self.name
            ) from None
        except EdgeTTSException:
            raise TTSError(
                "Edge TTS 未返回完整音频，请检查音色或稍后重试。", provider=self.name
            ) from None
        except ValueError:
            raise TTSConfigError("请检查 Edge TTS 音色和语速。", provider=self.name) from None
        return output


class _HTTPTTSProvider(TTSProvider):
    default_base_url = ""

    def _base_url(self, *, custom: bool = False) -> SplitResult:
        try:
            return validate_tts_url(
                self._settings.tts_api_base_url or self.default_base_url, custom=custom
            )
        except ValueError as exc:
            raise TTSConfigError(str(exc), provider=self.name) from None

    async def _post(
        self, endpoint: str, headers: dict[str, str], body: dict[str, Any]
    ) -> httpx.Response:
        kwargs = self._proxy_manager.httpx_client_kwargs("tts", target_url=endpoint, timeout=60.0)
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                response = await client.post(endpoint, headers=headers, json=body)
        except (httpx.InvalidURL, httpx.LocalProtocolError, ValueError):
            raise TTSConfigError(
                f"请检查 {self.label} 的地址、请求头和请求体配置。", provider=self.name
            ) from None
        except httpx.TimeoutException:
            raise TTSError(f"{self.label} 语音合成请求超时。", provider=self.name) from None
        except httpx.HTTPError:
            raise TTSError(
                f"{self.label} 连接失败，请检查网络和 TTS 代理。", provider=self.name
            ) from None
        if not 200 <= response.status_code < 300:
            raise self._status_error(response.status_code)
        return response

    @abstractmethod
    async def _request_audio(self, text: str, voice: str) -> httpx.Response:
        pass

    def _response_audio(self, response: httpx.Response) -> tuple[bytes, str]:
        media_type = _content_type(response)
        if media_type == "application/json" or media_type.endswith("+json"):
            return self._json_audio(response)
        return response.content, media_type

    def _json_audio(self, response: httpx.Response) -> tuple[bytes, str]:
        raise TTSError(
            f"{self.label} 返回了 JSON，未返回音频。",
            provider=self.name,
            status_code=response.status_code,
        )

    async def write_audio(self, text: str, output: Path, *, voice: str) -> Path:
        response = await self._request_audio(text, voice)
        data, media_type = self._response_audio(response)
        if not data:
            raise TTSError(
                f"{self.label} 返回了空音频。", provider=self.name, status_code=response.status_code
            )
        path = output.with_suffix(_audio_suffix(data, media_type))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise TTSError("写入语音文件失败，请检查媒体目录。", provider=self.name) from None
        return path


@register_tts_provider
class CartesiaTTSProvider(_HTTPTTSProvider):
    name = "cartesia"
    label = "Cartesia"
    default_base_url = "https://api.cartesia.ai"
    default_model = "sonic-3.6"

    def is_configured(self) -> bool:
        return bool(self._settings.tts_api_key.strip())

    async def _request_audio(self, text: str, voice: str) -> httpx.Response:
        settings = self._settings
        api_key = settings.tts_api_key.strip()
        if not api_key:
            raise TTSConfigError("请先配置 Cartesia API Key。", provider=self.name)
        if not voice:
            raise TTSConfigError("请配置 Cartesia 音色 ID（TTS_VOICE）。", provider=self.name)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Cartesia-Version": settings.tts_cartesia_version.strip() or DEFAULT_CARTESIA_VERSION,
            "Content-Type": "application/json",
        }
        body = {
            "model_id": self.effective_model(),
            "transcript": text,
            "voice": {"mode": "id", "id": voice},
            "output_format": {"container": "mp3", "sample_rate": 44100, "bit_rate": 128000},
        }
        if language := settings.tts_language.strip():
            body["language"] = language
        return await self._post(_endpoint(self._base_url(), "/tts/bytes"), headers, body)


@register_tts_provider
class OpenAITTSProvider(_HTTPTTSProvider):
    name = "openai"
    label = "OpenAI"
    default_base_url = "https://api.openai.com/v1"
    default_model = "tts-1"

    def is_configured(self) -> bool:
        return bool(self._settings.tts_api_key.strip() or self._settings.tts_api_base_url.strip())

    def effective_voice(self, voice: str | None = None) -> str:
        return super().effective_voice(voice) or "alloy"

    async def _request_audio(self, text: str, voice: str) -> httpx.Response:
        base = self._base_url()
        api_key = self._settings.tts_api_key.strip()
        if base.hostname == "api.openai.com" and not api_key:
            raise TTSConfigError("请先配置 OpenAI API Key。", provider=self.name)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = {
            "model": self.effective_model(),
            "input": text,
            "voice": voice,
            "response_format": "mp3",
            "speed": _rate_to_speed(self._settings.tts_rate),
        }
        return await self._post(_endpoint(base, "/audio/speech"), headers, body)


@register_tts_provider
class ElevenLabsTTSProvider(_HTTPTTSProvider):
    name = "elevenlabs"
    label = "ElevenLabs"
    default_base_url = "https://api.elevenlabs.io"
    default_model = "eleven_multilingual_v2"

    def is_configured(self) -> bool:
        return bool(self._settings.tts_api_key.strip())

    async def _request_audio(self, text: str, voice: str) -> httpx.Response:
        api_key = self._settings.tts_api_key.strip()
        if not api_key:
            raise TTSConfigError("请先配置 ElevenLabs API Key。", provider=self.name)
        if not voice:
            raise TTSConfigError("请配置 ElevenLabs 音色 ID（TTS_VOICE）。", provider=self.name)
        base = self._base_url()
        parts = base.path.rstrip("/").split("/")
        voice_id = quote(voice, safe="")
        if "text-to-speech" in parts:
            index = parts.index("text-to-speech") + 1
            parts[index : index + 1] = [voice_id]
        else:
            if parts[-1] != "v1":
                parts.append("v1")
            parts.extend(("text-to-speech", voice_id))
        headers = {
            "xi-api-key": api_key,
            "Accept": "audio/mpeg",
            "Content-Type": "application/json",
        }
        body = {"text": text, "model_id": self.effective_model()}
        if language := self._settings.tts_language.strip():
            body["language_code"] = language
        return await self._post(base._replace(path="/".join(parts)).geturl(), headers, body)


@register_tts_provider
class CustomHTTPTTSProvider(_HTTPTTSProvider):
    name = "custom"
    label = "自定义 HTTP TTS"

    def is_configured(self) -> bool:
        return bool(self._settings.tts_api_base_url.strip())

    async def _request_audio(self, text: str, voice: str) -> httpx.Response:
        endpoint = self._base_url(custom=True).geturl()
        settings = self._settings
        model, language, api_key = (
            self.effective_model(),
            settings.tts_language.strip(),
            settings.tts_api_key.strip(),
        )
        try:
            headers = parse_tts_custom_headers(settings.tts_custom_headers, api_key=api_key)
            body = parse_tts_custom_body(settings.tts_custom_body)
        except ValueError as exc:
            raise TTSConfigError(str(exc), provider=self.name) from None
        header_names = {name.lower() for name in headers}
        if "content-type" not in header_names:
            headers["Content-Type"] = "application/json"
        if api_key and "authorization" not in header_names:
            headers["Authorization"] = f"Bearer {api_key}"

        if settings.tts_custom_body.strip():
            body = _substitute(
                body,
                {
                    "text": text,
                    "voice": voice,
                    "model": model,
                    "language": language,
                    "rate": settings.tts_rate,
                    "speed": _rate_to_speed(settings.tts_rate),
                    "api_key": api_key,
                },
            )
        else:
            body = {"text": text}
            body.update(
                {
                    key: value
                    for key, value in {"voice": voice, "model": model, "language": language}.items()
                    if value
                }
            )
            body["format"] = "mp3"
        return await self._post(endpoint, headers, body)

    def _json_audio(self, response: httpx.Response) -> tuple[bytes, str]:
        media_type = ""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                data = payload.get("data")
                candidates = [payload.get("audio"), payload.get("audio_base64"), data]
                if isinstance(data, dict):
                    candidates.extend((data.get("audio"), data.get("audio_base64")))
                for item in candidates:
                    if isinstance(item, str) and (encoded := item.strip()):
                        label, _, value = encoded.partition(",")
                        label = label.lower()
                        if label.startswith("data:audio/") and label.endswith(";base64"):
                            media_type = label[5:].partition(";")[0]
                            encoded = value
                        return base64.b64decode("".join(encoded.split()), validate=True), media_type
        except (ValueError, RecursionError):
            pass
        raise TTSError(
            "自定义 HTTP TTS 的 JSON 响应缺少有效的 Base64 音频。",
            provider=self.name,
            status_code=response.status_code,
        )


class TTSClient:
    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)

    def provider_name(self) -> str:
        return self._settings.tts_provider.strip().lower() or "edge"

    def _provider(self) -> TTSProvider | None:
        if provider := TTS_PROVIDERS.get(self.provider_name()):
            return provider(self._settings, self._proxy_manager)
        return None

    def effective_model(self) -> str:
        provider = self._provider()
        return provider.effective_model() if provider is not None else ""

    def effective_voice(self) -> str:
        provider = self._provider()
        return provider.effective_voice() if provider is not None else self._settings.tts_voice

    def is_configured(self) -> bool:
        provider = self._provider()
        return provider is not None and provider.is_configured()

    async def synthesize(
        self,
        text: str,
        output_dir: Path,
        *,
        voice: str | None = None,
        fmt: str = "mp3",
        strict: bool = False,
    ) -> Path:
        clean_text = _speech_text(text)
        if not clean_text:
            raise ValueError("No speakable text remains for TTS")

        provider = self._provider()
        if provider is None:
            raise TTSConfigError("请配置受支持的 TTS 提供方。", provider=self.provider_name())
        if provider.name == "cartesia" and not provider.is_configured() and not strict:
            _LOG.warning("未配置 Cartesia API Key，本次语音合成改用 Edge TTS。")
            provider = EdgeTTSProvider(self._settings, self._proxy_manager)
            voice = DEFAULT_TTS_VOICE

        source = output_dir / f"tts-{uuid4().hex}.mp3"
        converted = result = None
        try:
            source = await provider.write_audio(
                clean_text, source, voice=provider.effective_voice(voice)
            )
            fmt = fmt.lower()
            if fmt in {"ogg", "mp3"} and source.suffix != f".{fmt}" and ffmpeg_available():
                converted = source.with_suffix(f".{fmt}")
                try:
                    result = await convert_audio(source, fmt)
                except (RuntimeError, OSError):
                    raise TTSError(
                        f"FFmpeg 语音转码失败（{fmt.upper()}）。", provider=provider.name
                    ) from None
            else:
                result = source
            return result
        finally:
            for path in (source, converted):
                if path is not None and path != result:
                    with suppress(OSError):
                        path.unlink(missing_ok=True)
