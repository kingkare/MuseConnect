"""DingTalk Stream callbacks, session replies, and robot OpenAPI push."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import mimetypes
import re
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from inspect import signature
from pathlib import Path
from time import monotonic, time
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import httpx
from websockets.asyncio import client as websockets
from websockets.exceptions import WebSocketException

from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.core.formatter import split_message
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    OutboundMessage,
)
from muse_connect.proxy import ProxyManager, ProxyRequiredError

logger = logging.getLogger(__name__)

_API_ROOT = "https://api.dingtalk.com/v1.0"
_OAPI_ROOT = "https://oapi.dingtalk.com"
_OPEN_CONNECTION = f"{_API_ROOT}/gateway/connections/open"
_MEDIA_UPLOAD = f"{_OAPI_ROOT}/media/upload"
_ROBOT_TOPIC = "/v1.0/im/bot/messages/get"
_TOKEN_HEADER = "x-acs-dingtalk-access-token"
_ROBOT_PERMISSION = "企业内机器人发送消息权限"
_STORAGE_PERMISSION = "企业存储文件下载信息读权限"
_UPLOAD_PERMISSION = "调用企业API时需要具备的基本权限"
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_MARKDOWN_CHARS = 3800
_MAX_MSG_PARAM_BYTES = 15000
# Endpoint-specific media/upload limits, rather than the generic legacy error table.
_UPLOAD_LIMIT_MB = {"image": 20, "file": 20, "voice": 2, "video": 20}
_UPLOAD_EXTENSIONS = {
    "image": {"jpg", "jpeg", "gif", "png", "bmp"},
    "voice": {"amr", "mp3", "wav", "ogg"},
    "video": {"mp4"},
}
_MAX_QUOTE_ENTRIES = 200
_QUOTE_TTL = 24 * 60 * 60
_MAX_THROTTLE_DELAY = 3.0
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
# Wire-level debug logs contain tickets, signed webhooks, and callback payloads.
_WS_LOG = logging.Logger(f"{__name__}.websocket")
_WS_LOG.disabled = True
_PRIVATE_HTTP = ContextVar("dingtalk_private_http", default=False)
_MEDIA_KINDS = {
    "picture": AttachmentKind.IMAGE,
    "image": AttachmentKind.IMAGE,
    "file": AttachmentKind.FILE,
    "audio": AttachmentKind.VOICE,
    "voice": AttachmentKind.VOICE,
    "video": AttachmentKind.VIDEO,
}
_UPLOAD_TYPES = {
    AttachmentKind.IMAGE: "image",
    AttachmentKind.VOICE: "voice",
    AttachmentKind.AUDIO: "voice",
    AttachmentKind.VIDEO: "video",
}
_MEDIA_LABELS = {
    AttachmentKind.IMAGE: "图片",
    AttachmentKind.FILE: "文件",
    AttachmentKind.VOICE: "语音",
    AttachmentKind.AUDIO: "语音",
    AttachmentKind.VIDEO: "视频",
}
_GENERIC_MIME_TYPES = {"", "application/octet-stream", "binary/octet-stream", "application/binary"}
_PERMISSION_CODES = {
    "60011",
    "41044",
    "auth.error",
    "accessdenied",
    "forbidden",
    "forbidden.nopermission",
    "forbidden.accessdenied",
    "forbidden.accessdenied.accessdenied",
    "forbidden.accessdenied.nopermission",
    "forbidden.accessdenied.permissiondenied",
}
_THROTTLE_CODES = {
    "45009",
    "90002",
    "90005",
    "90006",
    "90014",
    "90018",
    "toomanyrequests",
    "send.bytoken.toofast",
    "send.too.fast",
    "too.many.group",
    "too.many.people",
}
_API_REASONS = {
    "40004": "媒体格式不受支持",
    "40005": "文件格式不受支持",
    "40006": "文件大小不符合钉钉限制",
    "invalidparameter.robotcode.downloadcode": "附件下载码已失效，请重发附件",
    "invalidparameter.robotcode.auth": "应用、机器人编码或附件下载码不匹配",
    "forbidden.accessdenied.apicountlimitfororg": "组织的接口调用额度已用完",
    "invalidparameter.msg.unsupport": "钉钉拒绝了此消息类型",
}
_LEGACY_TOKEN_ERRORS = {"40001", "40014", "42001"}
_Chat = tuple[ChatScope, str]
_Media = tuple[AttachmentKind, dict[str, Any]]


class _PrivateHTTPFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _PRIVATE_HTTP.get()


_HTTP_FILTER = _PrivateHTTPFilter()


@contextmanager
def _private_http() -> Iterator[None]:
    marker = _PRIVATE_HTTP.set(True)
    try:
        yield
    finally:
        _PRIVATE_HTTP.reset(marker)


class _DingTalkError(RuntimeError):
    def __init__(self, reason: str, *, code: str = "") -> None:
        super().__init__(reason)
        self.code = code


@dataclass(frozen=True, slots=True)
class _QuoteEntry:
    expires_at: float
    sender: str
    text: str
    attachments: tuple[Attachment, ...]


def _stream_url(endpoint: str, ticket: str) -> str:
    target = urlsplit(endpoint if "://" in endpoint else f"wss://{endpoint}")
    local_ws = target.scheme == "ws" and target.hostname in ("localhost", "127.0.0.1", "::1")
    if not target.hostname or (target.scheme != "wss" and not local_ws):
        raise _DingTalkError("钉钉返回的 Stream 地址无效。")
    query = [
        (key, value)
        for key, value in parse_qsl(target.query, keep_blank_values=True)
        if key != "ticket"
    ]
    return target._replace(query=urlencode([*query, ("ticket", ticket)]), fragment="").geturl()


def _basename(name: str) -> str:
    if "://" in name:
        return ""
    name = name.replace("\\", "/").rsplit("/", 1)[-1].split("?", 1)[0]
    name = re.sub(r"[\x00-\x1f\x7f]", " ", name).strip()
    return "" if name in {".", ".."} else name


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str) and value.lstrip().startswith("{"):
        with suppress(ValueError):
            value = json.loads(value)
    return value if isinstance(value, dict) else {}


def _string(*values: Any) -> str:
    return next((value for value in values if isinstance(value, str) and value.strip()), "")


def _identifier(*values: Any) -> str:
    return _string(*(str(value) if type(value) is int else value for value in values))


def _filename(info: dict[str, Any]) -> str:
    return _basename(_string(info.get("fileName"), info.get("file_name"), info.get("filename")))


def _download_code(info: dict[str, Any]) -> str:
    return _string(info.get("downloadCode"), info.get("pictureDownloadCode"))


def _media_label(kind: AttachmentKind, filename: str = "") -> str:
    label = _MEDIA_LABELS[kind]
    return f"[{label}：{filename}]" if kind == AttachmentKind.FILE and filename else f"[{label}]"


def _callback_body(data: dict[str, Any], *, quoted: bool = False) -> tuple[str, list[_Media]]:
    raw_text, raw_content = data.get("text"), data.get("content")
    text_obj, content = _object(raw_text), _object(raw_content)
    msg_type = _string(data.get("msgtype"), data.get("msgType")).lower()
    text = _string(
        text_obj.get("content"),
        content.get("text"),
        content.get("content"),
        _object(content.get("text")).get("content"),
    )
    if msg_type in ("", "text", "markdown") and not text:
        text = _string(
            *(
                value
                for value in (raw_text, raw_content)
                if isinstance(value, str) and not value.lstrip().startswith("{")
            )
        )
    if kind := _MEDIA_KINDS.get(msg_type):
        info = data | content
        if quoted:
            caption = text or _string(info.get("recognition"))
            text = " ".join(filter(None, (_media_label(kind, _filename(info)), caption)))
        return text.strip(), [(kind, info)]
    if msg_type != "richtext":
        return text.strip(), []

    fragments, media = [], []
    parts = content.get("richText") or content.get("rich_text") or data.get("richText")
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict):
                continue
            fragments.append(_string(part.get("text")))
            kind = _MEDIA_KINDS.get(_string(part.get("type"), part.get("msgType")).lower())
            if not kind and part.get("pictureDownloadCode"):
                kind = AttachmentKind.IMAGE
            if kind:
                media.append((kind, part))
                if quoted:
                    fragments.append(_media_label(kind, _filename(part)))
    return ("".join(fragments).strip() or text.strip()), media


def _reply_payload(data: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]] | None:
    # Stream captures put replies in text for text messages and content for richText.
    containers = (_object(data.get("text")), _object(data.get("content")), data)
    quoted = next(
        (
            reply
            for container in containers
            if (
                reply := _object(container.get("repliedMsg"))
                or _object(container.get("quoteMessage"))
            )
        ),
        {},
    )
    raw_ids = (
        quoted.get("msgId"),
        quoted.get("messageId"),
        quoted.get("originalMsgId"),
        *(container.get("originalMsgId") for container in containers),
    )
    reply_ids = tuple(dict.fromkeys(value for raw in raw_ids if (value := _identifier(raw))))
    if quoted or reply_ids or any(c.get("isReplyMsg") in (True, "true", "1") for c in containers):
        return quoted, reply_ids
    return None


def _positive_number(value: Any) -> float | None:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    with suppress(ValueError, OverflowError):
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    return None


def _available_path(path: str | None) -> bool:
    with suppress(OSError, ValueError):
        return bool(path and Path(path).is_file())
    return False


def _sniff_mime(prefix: bytes, kind: AttachmentKind, filename: str) -> str:
    for magic, mime in (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"BM", "image/bmp"),
        (b"%PDF-", "application/pdf"),
        (b"OggS", "audio/ogg"),
        (b"#!AMR", "audio/amr"),
        (b"ID3", "audio/mpeg"),
        (b"fLaC", "audio/flac"),
    ):
        if prefix.startswith(magic):
            return mime
    if prefix.startswith(b"RIFF"):
        if prefix[8:12] == b"WEBP":
            return "image/webp"
        if prefix[8:12] == b"WAVE":
            return "audio/wav"
    if prefix[4:8] == b"ftyp":
        return "audio/mp4" if kind == AttachmentKind.VOICE else "video/mp4"
    if kind == AttachmentKind.VOICE and len(prefix) >= 2 and prefix[0] == 0xFF:
        if prefix[1] & 0xE6 == 0xE2:  # MPEG audio sync + Layer III
            return "audio/mpeg"
    guessed = mimetypes.guess_type(filename)[0]
    if prefix.startswith(b"PK\x03\x04"):
        if guessed and guessed.startswith(
            ("application/vnd.openxmlformats", "application/vnd.oasis")
        ):
            return guessed
        return "application/zip"
    return guessed or "application/octet-stream"


def _api_code(result: dict[str, Any]) -> str:
    code = _identifier(result.get("errcode"), result.get("code"))
    if code == "88":
        code = _identifier(result.get("sub_code")) or code
    return "" if code.lower() in ("0", "ok", "success", "200") else code.lower()


def _throttled(status: int, code: str, result: dict[str, Any]) -> bool:
    return (
        status == 429
        or code in _THROTTLE_CODES
        or "throttling" in code
        or "qpslimit" in code
        or bool(result.get("flowControlledStaffIdList"))
    )


def _api_error(operation: str, status: int, code: str, permission: str) -> _DingTalkError:
    # Text returned by the API can contain the original request. Use controlled reasons/codes.
    reason = _API_REASONS.get(code)
    if not reason and permission and (status == 403 or code in _PERMISSION_CODES):
        reason = f"缺少「{permission}」，请在钉钉开放平台授权"
    numeric_code = f"，错误码 {code}" if re.fullmatch(r"[0-9]{1,8}", code) else ""
    return _DingTalkError(
        f"{reason or f'钉钉{operation}失败'}（HTTP {status}{numeric_code}）",
        code=code,
    )


def _read_upload(path: Path, limit_mb: int) -> bytes:
    limit = limit_mb * 1024 * 1024
    try:
        if not path.is_file():
            raise _DingTalkError("找不到本地附件")
        if path.stat().st_size > limit:
            raise _DingTalkError(f"附件超过钉钉上传限制（{limit_mb} MB）")
        with path.open("rb") as source:
            content = source.read(limit + 1)
    except (OSError, ValueError):
        raise _DingTalkError("无法读取本地附件") from None
    if len(content) > limit:
        raise _DingTalkError(f"附件超过钉钉上传限制（{limit_mb} MB）")
    if not content:
        raise _DingTalkError("本地附件为空")
    return content


def _public_attachment_url(url: str) -> str:
    with suppress(ValueError):
        target = urlsplit(url)
        if (
            target.scheme in ("http", "https")
            and target.hostname
            and target.username is None
            and not (target.query or target.fragment)
        ):
            return url
    return ""


def _markdown_param(text: str) -> dict[str, str]:
    return {"title": "MuseConnect", "text": text}


def _encode_param(param: dict[str, str]) -> str:
    return json.dumps(param, ensure_ascii=False, separators=(",", ":"))


def _markdown_chunks(text: str) -> list[str]:
    def split(limit: int) -> list[str]:
        try:
            return split_message(text, limit)
        except ValueError:
            return [text[i : i + limit] for i in range(0, len(text), limit)]

    chunks = split(_MARKDOWN_CHARS)
    if any(
        len(_encode_param(_markdown_param(chunk)).encode()) > _MAX_MSG_PARAM_BYTES
        for chunk in chunks
    ):
        # Four bytes per UTF-8 code point; JSON can expand raw control characters to six.
        width = 6 if re.search(r"[\x00-\x1f]", text) else 4
        chunks = split((_MAX_MSG_PARAM_BYTES - len(_encode_param(_markdown_param("")))) // width)
    return chunks


async def _media_tool(program: str, *args: str) -> bytes:
    # FFmpeg is already part of the Docker runtime; neither tool is required for files/images.
    try:
        proc = await asyncio.create_subprocess_exec(
            program,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except (OSError, NotImplementedError):
        return b""
    try:
        async with asyncio.timeout(8):
            output, _ = await proc.communicate()
        return output if proc.returncode == 0 else b""
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return b""


async def _media_duration(path: Path, duration_sec: float | None) -> float | None:
    if seconds := _positive_number(duration_sec):
        return seconds
    output = await _media_tool(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        "-i",
        str(path.absolute()),
    )
    return _positive_number(output.decode("ascii", errors="ignore").strip())


class DingTalkAdapter(ChannelAdapter):
    channel_type = ChannelType.DINGTALK
    split_assistant_messages = True

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._connected = False
        self._last_error: str | None = None
        self._seen_ids: OrderedDict[str, None] = OrderedDict()
        self._webhooks: dict[_Chat, tuple[str, int]] = {}
        self._quotes: OrderedDict[tuple[ChatScope, str, str], _QuoteEntry] = OrderedDict()
        self._progress: dict[tuple[str, str], tuple[ChatScope, str]] = {}
        self._progress_blocked: OrderedDict[_Chat, None] = OrderedDict()
        self._token_lock = asyncio.Lock()
        self._token = ""
        self._token_expires_at = 0.0
        self._legacy_token: tuple[str, float] = ("", 0.0)
        # HTTPX logs URLs at INFO, including signed session and media URLs.
        for name in (
            "httpx",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.connection",
            "httpcore.proxy",
            "httpcore.socks",
        ):
            logging.getLogger(name).addFilter(_HTTP_FILTER)

    def _client_for(self, url: str) -> httpx.AsyncClient:
        try:
            kwargs = self._proxy_manager.httpx_client_kwargs("dingtalk", target_url=url)
            route = kwargs["proxy"]
            client = self._clients.get(route)
            if client is None:
                client = self._clients[route] = httpx.AsyncClient(**kwargs)
            return client
        except ProxyRequiredError as exc:
            self._last_error = str(exc)
            raise
        except (ValueError, ImportError, httpx.InvalidURL):
            raise _DingTalkError("钉钉 HTTP 代理配置无效。") from None

    async def _post(
        self,
        url: str,
        body: dict[str, Any],
        *,
        operation: str,
        token: str | None = None,
        permission: str = "",
    ) -> dict[str, Any]:
        headers = {_TOKEN_HEADER: token} if token else None
        return await self._request_json(
            "POST",
            url,
            operation=operation,
            permission=permission,
            json=body,
            headers=headers,
        )

    async def _request_json(
        self, method: str, url: str, *, operation: str, permission: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        for attempt in range(2):
            try:
                with _private_http():
                    response = await self._client_for(url).request(method, url, **kwargs)
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                raise _DingTalkError(f"钉钉{operation}失败（{type(exc).__name__}）") from None
            result = None
            with suppress(ValueError):
                result = response.json()
            parsed = result if isinstance(result, dict) else {}
            code = _api_code(parsed)
            status = response.status_code
            if _throttled(status, code, parsed):
                if attempt == 0:
                    delay = _positive_number(response.headers.get("Retry-After")) or 1.0
                    await asyncio.sleep(min(_MAX_THROTTLE_DELAY, max(0.25, delay)))
                    continue
                raise _DingTalkError(f"钉钉请求频率受限，请稍后再试（HTTP {status}）")
            if not response.is_success or code or parsed.get("success") is False:
                raise _api_error(operation, status, code, permission)
            if not isinstance(result, dict):
                raise _DingTalkError(f"钉钉{operation}返回无效响应（HTTP {status}）")
            return result
        raise AssertionError("unreachable")

    @property
    def _robot_code(self) -> str:
        return self._settings.dingtalk_robot_code or self._settings.dingtalk_client_id

    async def start(self) -> None:
        async with self._lifecycle_lock:
            self._start_stream()

    def _start_stream(self) -> None:
        if not self._settings.dingtalk_enabled or (self._ws_task and not self._ws_task.done()):
            return
        if not self._settings.dingtalk_client_id or not self._settings.dingtalk_client_secret:
            self._last_error = "请配置钉钉 Client ID 和 Client Secret。"
            return
        self._ws_task = asyncio.create_task(self._run_stream())

    async def _disconnect(self) -> None:
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._connected = False

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._disconnect()
            tasks = tuple(self._inbound_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._webhooks.clear()
            self._seen_ids.clear()
            self._quotes.clear()
            self._progress.clear()
            self._progress_blocked.clear()
            self._token = ""
            self._token_expires_at = 0.0
            self._legacy_token = ("", 0.0)

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            running = self._ws_task is not None and not self._ws_task.done()
            await self._disconnect()
            await self._close_clients()
            self._progress_blocked.clear()
            if running:
                self._start_stream()

    async def _run_stream(self) -> None:
        delay = 1.0
        while True:
            try:
                await self._stream_connection()
                self._last_error = "钉钉 Stream 已断开，正在重连。"
            except (ProxyRequiredError, _DingTalkError) as exc:
                self._last_error = str(exc)
            except ImportError:
                self._last_error = "钉钉 Stream 使用 SOCKS 代理需要安装 python-socks[asyncio]。"
            except (OSError, WebSocketException, ValueError) as exc:
                self._last_error = f"钉钉 Stream 连接失败（{type(exc).__name__}）。"
            finally:
                if self._connected:
                    delay = 1.0
                self._connected = False
            logger.warning("%s", self._last_error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    async def _stream_connection(self) -> None:
        result = await self._post(
            _OPEN_CONNECTION,
            {
                "clientId": self._settings.dingtalk_client_id,
                "clientSecret": self._settings.dingtalk_client_secret,
                "subscriptions": [{"type": "CALLBACK", "topic": _ROBOT_TOPIC}],
                "ua": "MuseConnect/0.5",
            },
            operation="注册 Stream 连接",
        )
        endpoint, ticket = result.get("endpoint"), result.get("ticket")
        if (
            not isinstance(endpoint, str)
            or not endpoint
            or not isinstance(ticket, str)
            or not ticket
        ):
            raise _DingTalkError("钉钉 Stream 未返回连接地址或票据。")
        url = _stream_url(endpoint, ticket)
        proxy = self._proxy_manager.resolve("dingtalk", target_url=url)
        kwargs: dict[str, Any] = {"logger": _WS_LOG, "close_timeout": 3.0}
        if _WS_SUPPORTS_PROXY:
            kwargs["proxy"] = proxy  # None explicitly disables system and environment proxies.
        elif proxy is not None:
            raise ProxyRequiredError("钉钉 Stream 代理需要 websockets 15 或更高版本。")
        if proxy is None:
            # A host override also prevents changing a direct connection's origin on redirect.
            kwargs["host"] = urlsplit(url).hostname
        async with websockets.connect(url, **kwargs) as socket:
            self._connected = True
            self._last_error = None
            try:
                await self._receive_stream(socket)
            except asyncio.CancelledError:
                await socket.close()
                raise

    async def _receive_stream(self, socket: websockets.ClientConnection) -> None:
        async for frame in socket:
            try:
                event = json.loads(frame)
            except ValueError:
                continue
            if not isinstance(event, dict) or not isinstance(headers := event.get("headers"), dict):
                continue
            topic, kind = headers.get("topic"), event.get("type")
            data = event.get("data", "{}")
            if kind == "SYSTEM" and topic == "disconnect":
                return
            callback = kind == "CALLBACK" and topic == _ROBOT_TOPIC
            if not callback and (kind, topic) != ("SYSTEM", "ping"):
                continue
            await socket.send(
                json.dumps(
                    {
                        "code": 200,
                        "headers": {
                            "contentType": "application/json",
                            "messageId": headers.get("messageId"),
                        },
                        "message": "OK",
                        "data": "{}" if callback else data,
                    }
                )
            )
            if callback:
                # Muse turns and media downloads must never delay Stream acknowledgments.
                task = asyncio.create_task(self._handle_callback(data))
                self._inbound_tasks.add(task)
                task.add_done_callback(self._inbound_tasks.discard)

    async def _handle_callback(self, raw: str | dict[str, Any]) -> None:
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(data, dict):
                await self._handle_message(data)
        except Exception as exc:
            logger.warning("钉钉回调处理失败（%s）。", type(exc).__name__)

    def _cache_webhook(self, key: _Chat, data: dict[str, Any]) -> None:
        url = data.get("sessionWebhook")
        try:
            expires_at = int(data.get("sessionWebhookExpiredTime", 0))
        except (TypeError, ValueError):
            return
        now = int(time() * 1000)
        if not isinstance(url, str) or not url.startswith("https://") or expires_at <= now:
            return
        self._webhooks = {chat: hook for chat, hook in self._webhooks.items() if hook[1] > now}
        current = self._webhooks.get(key)
        if current is None or expires_at >= current[1]:
            self._webhooks[key] = (url, expires_at)

    def _remember(
        self,
        chat: _Chat,
        message_id: str,
        sender: str,
        text: str,
        attachments: tuple[Attachment, ...] = (),
    ) -> None:
        if not message_id:
            return
        now = monotonic()
        while self._quotes and next(iter(self._quotes.values())).expires_at <= now:
            self._quotes.popitem(last=False)
        key = (*chat, message_id)
        local_files = tuple(
            item.model_copy(update={"url": None, "data_b64": None})
            for item in attachments
            if item.local_path
        )
        self._quotes[key] = _QuoteEntry(now + _QUOTE_TTL, sender, text, local_files)
        self._quotes.move_to_end(key)
        if len(self._quotes) > _MAX_QUOTE_ENTRIES:
            self._quotes.popitem(last=False)

    def _lookup_quote(self, chat: _Chat, message_id: str) -> _QuoteEntry | None:
        key = (*chat, message_id)
        cached = self._quotes.get(key)
        if cached is not None and monotonic() >= cached.expires_at:
            self._quotes.pop(key, None)
            return None
        return cached

    async def _handle_message(self, data: dict[str, Any]) -> None:
        scope = {"1": ChatScope.PRIVATE, "2": ChatScope.GROUP}.get(
            str(data.get("conversationType"))
        )
        user = data.get("senderStaffId") or data.get("senderId")
        chat = user if scope == ChatScope.PRIVATE else data.get("conversationId")
        if scope is None or not user or not chat:
            return
        user_id, chat_id = str(user), str(chat)
        message_id = _identifier(data.get("msgId"), data.get("messageId"))
        if message_id:
            if message_id in self._seen_ids:
                return
            self._seen_ids[message_id] = None
            if len(self._seen_ids) > 500:
                self._seen_ids.popitem(last=False)
        chat_key = (scope, chat_id)
        self._cache_webhook(chat_key, data)
        text, media = _callback_body(data)
        user_name = _string(data.get("senderNick"))
        mentioned = scope == ChatScope.PRIVATE or bool(data.get("isInAtList")) or "@" in text
        # The code must be paired with the robot that received this callback.
        robot_code = _string(data.get("robotCode"), self._robot_code)
        union_id = _identifier(data.get("senderUnionId"))
        attachments, notes = await self._download_many(media, robot_code, union_id)
        is_audio = _string(data.get("msgtype"), data.get("msgType")).lower() in ("audio", "voice")
        if is_audio and not attachments:
            text = text or _string(_object(data.get("content")).get("recognition"))

        reply_id = reply_sender = reply_text = ""
        if reply := _reply_payload(data):
            quoted, reply_ids = reply
            cached = None
            reply_id = reply_ids[0] if reply_ids else ""
            for candidate in reply_ids:
                if cached := self._lookup_quote(chat_key, candidate):
                    reply_id = candidate
                    break
            sender_id = _identifier(quoted.get("senderId"), quoted.get("senderStaffId"))
            reply_sender = _string(
                quoted.get("senderNick"),
                quoted.get("senderName"),
                cached.sender if cached else "",
                "Muse" if sender_id and sender_id == data.get("chatbotUserId") else sender_id,
            )
            reply_text, quoted_media = _callback_body(quoted, quoted=True)
            # A voice quote is context for this turn, not a new voice input for the router.
            quoted_media = [
                (kind, item) for kind, item in quoted_media if kind != AttachmentKind.VOICE
            ]
            quote_files = [
                attachment
                for attachment in (cached.attachments if cached else ())
                if attachment.kind not in (AttachmentKind.VOICE, AttachmentKind.AUDIO)
                and _available_path(attachment.local_path)
            ]
            if len(quoted_media) > len(quote_files):
                fetched, failures = await self._download_many(quoted_media, robot_code, union_id)
                if fetched:
                    quote_files = fetched
                notes.extend(failures)
            if cached and (not reply_text or not (quoted.get("content") or quoted.get("text"))):
                reply_text = cached.text or reply_text
            reply_text = reply_text or "[原消息内容未提供]"
        else:
            quote_files = []
        cache_text, _ = _callback_body(data, quoted=True) if media else (text, [])
        self._remember(chat_key, message_id, user_name or user_id, cache_text, tuple(attachments))
        await self.emit_inbound(
            InboundMessage(
                channel=self.channel_type,
                scope=scope,
                chat_id=chat_id,
                user_id=user_id,
                user_name=user_name,
                message_id=message_id,
                text="\n".join(filter(None, (text, *notes))),
                reply_to_message_id=reply_id or None,
                reply_to_sender=reply_sender,
                reply_to_text=reply_text,
                mentioned_bot=mentioned,
                is_voice_input=is_audio and bool(attachments),
                attachments=[*attachments, *quote_files],
                raw={key: value for key, value in data.items() if key != "sessionWebhook"},
            )
        )

    async def _download_many(
        self,
        media: list[_Media],
        robot_code: str,
        union_id: str,
    ) -> tuple[list[Attachment], list[str]]:
        attachments, notes = [], []
        for kind, info in media:
            try:
                attachments.append(await self._download(kind, info, robot_code, union_id))
            except (_DingTalkError, ProxyRequiredError) as exc:
                logger.warning("钉钉附件下载失败：%s", exc)
                notes.append(f"[附件下载失败：{exc}]")
        return attachments, notes

    async def _access_token(self, *, legacy: bool = False) -> str:
        async with self._token_lock:
            started = monotonic()
            token, expires_at = (
                self._legacy_token if legacy else (self._token, self._token_expires_at)
            )
            if token and started < expires_at - 120:
                return token
            client_id, secret = (
                self._settings.dingtalk_client_id,
                self._settings.dingtalk_client_secret,
            )
            if legacy:
                result = await self._request_json(
                    "GET",
                    f"{_OAPI_ROOT}/gettoken",
                    operation="获取媒体上传令牌",
                    params={"appkey": client_id, "appsecret": secret},
                )
                token, ttl = result.get("access_token"), result.get("expires_in")
            else:
                result = await self._post(
                    f"{_API_ROOT}/oauth2/accessToken",
                    {"appKey": client_id, "appSecret": secret},
                    operation="获取访问令牌",
                )
                token, ttl = result.get("accessToken"), result.get("expireIn")
            if not isinstance(token, str) or not token or not isinstance(ttl, int) or ttl <= 0:
                raise _DingTalkError("钉钉返回的访问令牌或有效期无效")
            if legacy:
                self._legacy_token = (token, started + ttl)
            else:
                self._token, self._token_expires_at = token, started + ttl
            return token

    async def _download_location(
        self,
        info: dict[str, Any],
        robot_code: str,
        union_id: str,
    ) -> tuple[str, str, dict[str, str]]:
        if code := _download_code(info):
            result = await self._post(
                f"{_API_ROOT}/robot/messageFiles/download",
                {"downloadCode": code, "robotCode": robot_code},
                operation="获取附件下载地址",
                token=await self._access_token(),
                permission=_ROBOT_PERMISSION,
            )
            return _string(result.get("downloadUrl")), _filename(result), {}

        # Some file callbacks carry only a DingTalk Drive reference (fileId is dentryId).
        space_id, file_id = _identifier(info.get("spaceId")), _identifier(info.get("fileId"))
        if not (space_id and file_id):
            raise _DingTalkError("钉钉未提供附件下载码，请重发附件")
        if not union_id:
            raise _DingTalkError("钉钉仅提供了钉盘文件标识，请将文件作为附件重新发送")
        url = (
            f"{_API_ROOT}/storage/spaces/{quote(space_id, safe='')}/dentries/"
            f"{quote(file_id, safe='')}/downloadInfos/query"
        )
        result = await self._request_json(
            "POST",
            url,
            operation="获取钉盘下载地址",
            permission=_STORAGE_PERMISSION,
            params={"unionId": union_id},
            headers={_TOKEN_HEADER: await self._access_token()},
            json={"option": {"preferIntranet": False}},
        )
        signature_info = _object(result.get("headerSignatureInfo"))
        urls, headers = signature_info.get("resourceUrls"), signature_info.get("headers")
        if not isinstance(urls, list) or not isinstance(headers, dict):
            raise _DingTalkError("钉钉未返回钉盘下载信息")
        return (
            _string(*urls),
            _filename(result),
            {
                name: value
                for name, value in headers.items()
                if isinstance(name, str) and isinstance(value, str)
            },
        )

    async def _download(
        self,
        kind: AttachmentKind,
        info: dict[str, Any],
        robot_code: str,
        union_id: str,
    ) -> Attachment:
        url, returned_name, headers = await self._download_location(info, robot_code, union_id)
        try:
            target = urlsplit(url)
            if (
                target.scheme not in ("https", "http")
                or not target.hostname
                or target.username is not None
            ):
                raise ValueError
            # The documented OSS URL can say http://; keep the signature and use TLS.
            url = target._replace(scheme="https").geturl()
        except ValueError:
            raise _DingTalkError("钉钉未返回有效的附件下载地址") from None
        path: Path | None = None
        completed = False
        try:
            with _private_http():
                async with self._client_for(url).stream("GET", url, headers=headers) as response:
                    if not response.is_success:
                        hint = "，请重发附件" if response.status_code in (401, 403, 404) else ""
                        raise _DingTalkError(
                            f"下载链接请求失败（HTTP {response.status_code}）{hint}"
                        )
                    if (
                        _positive_number(response.headers.get("content-length")) or 0
                    ) > _MAX_DOWNLOAD_BYTES:
                        raise _DingTalkError("附件超过下载大小限制（20 MB）")
                    filename = _filename(info) or returned_name
                    chunks = response.aiter_bytes(64 * 1024)
                    first = await anext(chunks, b"")
                    mime_type = (
                        response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    )
                    if mime_type in _GENERIC_MIME_TYPES:
                        mime_type = _sniff_mime(first, kind, filename)
                    if mime_type == "application/octet-stream" and info.get("videoType") == "mp4":
                        mime_type = "video/mp4"
                    suffix = Path(filename).suffix.lower()
                    if suffix in ("", ".file"):
                        suffix = (
                            {"audio/ogg": ".ogg", "audio/amr": ".amr"}.get(mime_type)
                            or mimetypes.guess_extension(mime_type)
                            or ".bin"
                        )
                    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                        suffix = ".bin"
                    media_dir = self._settings.media_dir
                    media_dir.mkdir(parents=True, exist_ok=True)
                    path = media_dir / f"{uuid4().hex}{suffix}"
                    size = len(first)
                    if size > _MAX_DOWNLOAD_BYTES:
                        raise _DingTalkError("附件超过下载大小限制（20 MB）")
                    with path.open("wb") as output:
                        output.write(first)
                        async for chunk in chunks:
                            size += len(chunk)
                            if size > _MAX_DOWNLOAD_BYTES:
                                raise _DingTalkError("附件超过下载大小限制（20 MB）")
                            output.write(chunk)
            completed = True
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise _DingTalkError(f"钉钉附件读取失败（{type(exc).__name__}）") from None
        except OSError:
            raise _DingTalkError("无法保存钉钉附件，请检查本地媒体目录") from None
        finally:
            if not completed and path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
        duration_ms = _positive_number(info.get("duration"))
        return Attachment(
            kind=kind,
            filename=filename or f"{kind.value}{suffix}",
            mime_type=mime_type,
            local_path=str(path),
            size_bytes=size,
            duration_sec=duration_ms / 1000 if duration_ms else None,
            source_ref=_identifier(info.get("fileId")) or None,
        )

    async def send(self, message: OutboundMessage) -> str | None:
        chat = (message.scope, message.chat_id)
        first_id = await self._send_markdown(chat, message.text)
        for attachment in message.attachments:
            name = _basename(attachment.filename)
            local_name = _basename(attachment.local_path or "")
            if name in ("", "attachment"):
                name = local_name or "未命名附件"
            if local_name and not Path(name).suffix:
                name += Path(local_name).suffix
            if not attachment.local_path and (url := _public_attachment_url(attachment.url or "")):
                sent_id = await self._send_markdown(chat, f"附件：{name}\n{url}")
            else:
                try:
                    if not attachment.local_path:
                        raise _DingTalkError("缺少本地附件，请重新生成或提供文件")
                    result = await self._send_attachment(chat, attachment, name)
                except (_DingTalkError, ProxyRequiredError) as exc:
                    logger.warning("钉钉附件发送失败：%s", exc)
                    sent_id = await self._send_text(chat, f"附件 {name[:120]} 发送失败：{exc}")
                else:
                    sent_id = self._remember_sent(
                        chat,
                        result,
                        _media_label(attachment.kind, name),
                        (attachment,),
                    )
            first_id = first_id or sent_id
        return first_id

    def _remember_sent(
        self,
        chat: _Chat,
        result: dict[str, Any],
        text: str,
        attachments: tuple[Attachment, ...] = (),
    ) -> str | None:
        # Cache the actual platform IDs that may reappear in repliedMsg/originalMsgId.
        ids = dict.fromkeys(
            _identifier(result.get(field))
            for field in ("messageId", "msgId", "openMessageId", "processQueryKey")
        )
        ids.pop("", None)
        for message_id in ids:
            self._remember(chat, message_id, "Muse", text, attachments)
        return next(iter(ids), None)

    async def _send_markdown(self, chat: _Chat, text: str) -> str | None:
        first_id = None
        for chunk in filter(str.strip, _markdown_chunks(text)):
            sent_id = await self._send_text(chat, chunk, markdown=True)
            first_id = first_id or sent_id
        return first_id

    async def _send_text(self, chat: _Chat, text: str, *, markdown: bool = False) -> str | None:
        if markdown:
            msg_type, msg_key = "markdown", "sampleMarkdown"
            param = _markdown_param(text)
        else:
            msg_type, msg_key = "text", "sampleText"
            param = {"content": text}
        hook = self._webhooks.get(chat)
        if hook is not None and hook[1] > int(time() * 1000):
            try:
                result = await self._post(
                    hook[0],
                    {"msgtype": msg_type, msg_type: param},
                    operation="会话回复",
                )
            except _DingTalkError as exc:
                # DingTalk can expire the session before sessionWebhookExpiredTime.
                # Only a definite rejection is safe to resend via the robot API.
                if exc.code != "300001":
                    raise
                if self._webhooks.get(chat) == hook:
                    self._webhooks.pop(chat)
                result = await self._send_proactive(chat, msg_key, param)
        else:
            self._webhooks.pop(chat, None)
            result = await self._send_proactive(chat, msg_key, param)
        return self._remember_sent(chat, result, text)

    async def _upload(
        self,
        media_type: str,
        name: str,
        content: bytes,
        mime_type: str,
    ) -> str:
        async def request(token: str) -> dict[str, Any]:
            return await self._request_json(
                "POST",
                _MEDIA_UPLOAD,
                operation="上传媒体",
                permission=_UPLOAD_PERMISSION,
                params={"access_token": token, "type": media_type},
                files={"media": (name, content, mime_type)},
            )

        legacy = bool(self._legacy_token[0])
        token = await self._access_token(legacy=legacy)
        try:
            result = await request(token)
        except _DingTalkError as exc:
            # Media upload documents the legacy token endpoint. Switch only if OAPI rejects
            # the application token explicitly; do not replay on ambiguous upload failures.
            if legacy or exc.code not in _LEGACY_TOKEN_ERRORS:
                raise
            result = await request(await self._access_token(legacy=True))
        if media_id := _string(result.get("media_id"), result.get("mediaId")):
            return media_id
        raise _DingTalkError("钉钉上传响应缺少媒体标识")

    async def _send_attachment(
        self,
        chat: _Chat,
        attachment: Attachment,
        name: str,
    ) -> dict[str, Any]:
        path = Path(attachment.local_path or "")
        media_type = _UPLOAD_TYPES.get(attachment.kind, "file")
        extension = Path(name).suffix.lower().lstrip(".")
        if media_type in _UPLOAD_EXTENSIONS and extension not in _UPLOAD_EXTENSIONS[media_type]:
            formats = "、".join(sorted(_UPLOAD_EXTENSIONS[media_type]))
            raise _DingTalkError(f"钉钉当前支持的{_MEDIA_LABELS[attachment.kind]}格式：{formats}")
        content = await asyncio.to_thread(_read_upload, path, _UPLOAD_LIMIT_MB[media_type])
        mime = attachment.mime_type.partition(";")[0].strip().lower()
        if mime in _GENERIC_MIME_TYPES or not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime):
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if media_type == "voice":
            duration = await _media_duration(path, attachment.duration_sec)
            if duration is None:
                raise _DingTalkError("无法读取语音时长，请检查音频文件或安装 ffprobe")
            media_id = await self._upload(media_type, name, content, mime)
            return await self._send_proactive(
                chat,
                "sampleAudio",
                {"mediaId": media_id, "duration": str(max(1, round(duration * 1000)))},
            )

        media_id = await self._upload(media_type, name, content, mime)
        if media_type == "image":
            return await self._send_proactive(chat, "sampleImageMsg", {"photoURL": media_id})
        if media_type == "video":
            cover = await _media_tool(
                "ffmpeg",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-i",
                str(path.absolute()),
                "-vf",
                "scale=640:640:force_original_aspect_ratio=decrease",
                "-frames:v",
                "1",
                "-c:v",
                "mjpeg",
                "-f",
                "image2pipe",
                "pipe:1",
            )
            if cover and (duration := await _media_duration(path, attachment.duration_sec)):
                try:
                    cover_id = await self._upload("image", "cover.jpg", cover, "image/jpeg")
                except _DingTalkError as exc:
                    logger.warning("钉钉视频封面上传失败，将按文件发送：%s", exc)
                else:
                    return await self._send_proactive(
                        chat,
                        "sampleVideo",
                        {
                            "videoMediaId": media_id,
                            "videoType": "mp4",
                            "picMediaId": cover_id,
                            "duration": str(max(1, round(duration))),
                        },
                    )
        # File delivery also preserves a video if its cover/duration is unavailable.
        return await self._send_proactive(
            chat,
            "sampleFile",
            {"mediaId": media_id, "fileName": name, "fileType": extension or "file"},
        )

    async def _send_proactive(
        self,
        chat: _Chat,
        msg_key: str,
        param: dict[str, str],
    ) -> dict[str, Any]:
        scope, chat_id = chat
        if scope == ChatScope.PRIVATE:
            method, target = "oToMessages/batchSend", {"userIds": [chat_id]}
        else:
            method, target = "groupMessages/send", {"openConversationId": chat_id}
        result = await self._post(
            f"{_API_ROOT}/robot/{method}",
            {
                "robotCode": self._robot_code,
                **target,
                "msgKey": msg_key,
                "msgParam": _encode_param(param),
            },
            operation="主动推送",
            token=await self._access_token(),
            permission=_ROBOT_PERMISSION,
        )
        if result.get("invalidStaffIdList"):
            raise _DingTalkError("收件人不在机器人可用范围内，请检查应用的可见范围")
        return result

    def _block_progress(self, chat: _Chat) -> None:
        self._progress_blocked[chat] = None
        self._progress_blocked.move_to_end(chat)
        if len(self._progress_blocked) > _MAX_QUOTE_ENTRIES:
            self._progress_blocked.popitem(last=False)

    async def send_progress(
        self,
        chat_id: str,
        text: str,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
    ) -> str | None:
        chat = (scope, chat_id)
        if chat in self._progress_blocked:
            return None
        # Both send and recall use the same permission. A session webhook has no recall key.
        robot_code = self._robot_code
        try:
            result = await self._send_proactive(chat, "sampleText", {"content": text})
        except Exception:
            return None
        if not (process_key := _string(result.get("processQueryKey"))):
            self._block_progress(chat)
            return None
        self._progress[(chat_id, process_key)] = (scope, robot_code)
        return process_key

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        # edit_progress uses the base implementation (False); the router calls this next.
        progress = self._progress.pop((chat_id, message_id), None)
        if progress is None:
            return False
        scope, robot_code = progress
        method = "otoMessages/batchRecall" if scope == ChatScope.PRIVATE else "groupMessages/recall"
        body = {"robotCode": robot_code, "processQueryKeys": [message_id]}
        if scope == ChatScope.GROUP:
            body["openConversationId"] = chat_id
        try:
            result = await self._post(
                f"{_API_ROOT}/robot/{method}",
                body,
                operation="撤回消息",
                token=await self._access_token(),
                permission=_ROBOT_PERMISSION,
            )
            success = result.get("successResult")
            if isinstance(success, list) and message_id in success:
                return True
        except Exception:
            pass
        self._block_progress((scope, chat_id))
        return False

    def status(self) -> ChannelStatus:
        enabled = self._settings.dingtalk_enabled
        connected = enabled and self._connected
        detail = "已停用"
        if enabled:
            detail = (
                "钉钉 Stream 已连接" if connected else self._last_error or "等待钉钉 Stream 连接"
            )
        return ChannelStatus(
            channel=self.channel_type,
            enabled=enabled,
            connected=connected,
            detail=detail,
            extra={"last_error": self._last_error},
        )
