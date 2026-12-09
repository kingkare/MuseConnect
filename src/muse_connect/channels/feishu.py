"""Feishu / Lark bot API, protobuf long connection, and encrypted webhooks."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import mimetypes
import re
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from email.message import Message
from inspect import signature
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, quote
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from websockets.asyncio import client as websockets
from websockets.exceptions import WebSocketException
from websockets.uri import parse_uri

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
# The WebSocket URL returned by discovery has a short-lived credential in its query.
_WIRE_LOGGER = logging.Logger(f"{__name__}.wire", level=logging.CRITICAL + 1)
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
_FEISHU_ROOT = "https://open.feishu.cn"
_LARK_ROOT = "https://open.larksuite.com"
_IM = "/open-apis/im/v1"
_MESSAGE_EVENT = "im.message.receive_v1"
_MENTION = re.compile(r"@_user_\d+\b")
_REACTIONS = {"👀": "EYES", "👍": "THUMBSUP", "😢": "CRY"}
_RESOURCE_KINDS = {
    "image": AttachmentKind.IMAGE,
    "file": AttachmentKind.FILE,
    "audio": AttachmentKind.AUDIO,
    "media": AttachmentKind.VIDEO,
}
_MAX_UINT64 = (1 << 64) - 1
_MAX_EVENT_SIZE = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class FeishuFrame:
    """The pbbp2.Frame fields, with ordered, repeatable Header entries."""

    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: tuple[tuple[str, str], ...] = ()
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""


def _varint(value: int) -> bytes:
    if not 0 <= value <= _MAX_UINT64:
        raise ValueError("Invalid protobuf uint64")
    encoded = bytearray()
    while value >= 128:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _int32(value: int) -> int:
    if not -(1 << 31) <= value < (1 << 31):
        raise ValueError("Invalid protobuf int32")
    return value & _MAX_UINT64


def _length_delimited(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def encode_feishu_frame(frame: FeishuFrame) -> bytes:
    """Encode pbbp2.Frame, including the four required proto2 scalar fields."""
    values = (frame.seq_id, frame.log_id, _int32(frame.service), _int32(frame.method))
    output = bytearray()
    for number, value in enumerate(values, 1):
        output.extend(_varint(number << 3))
        output.extend(_varint(value))
    for key, value in frame.headers:
        header = _length_delimited(1, key.encode()) + _length_delimited(2, value.encode())
        output.extend(_length_delimited(5, header))
    for number, value in (
        (6, frame.payload_encoding.encode()),
        (7, frame.payload_type.encode()),
        (8, frame.payload),
        (9, frame.log_id_new.encode()),
    ):
        if value:
            output.extend(_length_delimited(number, value))
    return bytes(output)


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError("Truncated protobuf varint")
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            raise ValueError("Protobuf varint exceeds uint64")
        value |= (byte & 0x7F) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid protobuf varint")


def _wire_fields(data: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    offset = 0
    while offset < len(data):
        tag, offset = _read_varint(data, offset)
        number, wire_type = tag >> 3, tag & 7
        if not 0 < number < (1 << 29):
            raise ValueError("Invalid protobuf field number")
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
            yield number, wire_type, value
            continue
        if wire_type == 2:
            size, offset = _read_varint(data, offset)
        elif wire_type == 1:
            size = 8
        elif wire_type == 5:
            size = 4
        else:
            raise ValueError("Unsupported protobuf wire type")
        end = offset + size
        if end > len(data):
            raise ValueError("Truncated protobuf field")
        yield number, wire_type, data[offset:end]
        offset = end


def _decode_header(data: bytes) -> tuple[str, str]:
    fields: dict[int, str] = {}
    for number, wire_type, value in _wire_fields(data):
        if number in (1, 2):
            if wire_type != 2 or not isinstance(value, bytes):
                raise ValueError("Invalid pbbp2.Header")
            fields[number] = value.decode()
    if fields.keys() != {1, 2}:
        raise ValueError("Missing pbbp2.Header field")
    return fields[1], fields[2]


def decode_feishu_frame(data: bytes) -> FeishuFrame:
    """Decode pbbp2.Frame and ignore unknown fields of supported wire types."""
    scalars: dict[int, int] = {}
    optional: dict[int, bytes] = {}
    headers = []
    for number, wire_type, value in _wire_fields(data):
        if number <= 4:
            if wire_type != 0 or not isinstance(value, int):
                raise ValueError("Invalid pbbp2.Frame scalar")
            if number >= 3:  # int32, with negative values sign-extended on the wire.
                value &= 0xFFFFFFFF
                if value >= 1 << 31:
                    value -= 1 << 32
            scalars[number] = value
        elif number <= 9:
            if wire_type != 2 or not isinstance(value, bytes):
                raise ValueError("Invalid pbbp2.Frame field")
            if number == 5:
                headers.append(_decode_header(value))
            else:
                optional[number] = value
    if scalars.keys() != {1, 2, 3, 4}:
        raise ValueError("Missing pbbp2.Frame field")
    return FeishuFrame(
        seq_id=scalars[1],
        log_id=scalars[2],
        service=scalars[3],
        method=scalars[4],
        headers=tuple(headers),
        payload_encoding=optional.get(6, b"").decode(),
        payload_type=optional.get(7, b"").decode(),
        payload=optional.get(8, b""),
        log_id_new=optional.get(9, b"").decode(),
    )


class _FeishuError(RuntimeError):
    """An error safe to report without including the remote body or URL."""


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _json_object(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, (str, bytes)):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _positive_interval(value: Any, default: float) -> float:
    try:
        interval = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    return interval if math.isfinite(interval) and interval > 0 else default


def _filename(name: str) -> str:
    basename = name.replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", basename).strip(" .") or "attachment"


def _decrypt_event(encrypted: str, encrypt_key: str) -> dict[str, Any] | None:
    data = base64.b64decode(encrypted, validate=True)
    decryptor = Cipher(
        algorithms.AES(hashlib.sha256(encrypt_key.encode()).digest()), modes.CBC(data[:16])
    ).decryptor()
    padded = decryptor.update(data[16:]) + decryptor.finalize()
    unpadder = PKCS7(128).unpadder()
    return _json_object(unpadder.update(padded) + unpadder.finalize())


def _post_content(content: dict[str, Any], bot_open_id: str) -> tuple[str, list[str], bool]:
    post = _object(content.get("post")) or content
    if "content" not in post:
        post = next(
            (value for value in post.values() if isinstance(value, dict) and "content" in value), {}
        )
    lines = [_string(post.get("title"))]
    images = []
    mentioned = False
    for row in _items(post.get("content")):
        pieces = []
        for item in _items(row):
            element = _object(item)
            tag = element.get("tag")
            if tag == "img":
                if key := _string(element.get("image_key")):
                    images.append(key)
            elif tag == "at":
                user = _string(element.get("user_id"))
                is_bot = user == bot_open_id if bot_open_id else bool(_MENTION.search(user))
                mentioned |= is_bot
                if not is_bot and (name := _string(element.get("user_name"))):
                    pieces.append(f"@{name}")
            elif tag == "a":
                pieces.append(_string(element.get("text") or element.get("href")))
            elif tag in ("text", "code_block"):
                pieces.append(_string(element.get("text")))
        lines.append("".join(pieces))
    return "\n".join(filter(None, lines)), list(dict.fromkeys(images)), mentioned


def _event_bytes(
    frame: FeishuFrame,
    headers: dict[str, str],
    fragments: OrderedDict[str, tuple[int, dict[int, bytes]]],
) -> bytes | None:
    total = int(headers.get("sum", "1"))
    if total == 1:
        return frame.payload
    index = int(headers.get("seq", "-1"))
    message_id = headers.get("message_id")
    if not message_id or not 1 < total <= 64 or not 0 <= index < total:
        raise ValueError("Invalid Feishu fragment headers")
    count, parts = fragments.pop(message_id, (total, {}))
    if count != total:
        raise ValueError("Inconsistent Feishu fragment count")
    parts[index] = frame.payload
    if sum(map(len, parts.values())) > _MAX_EVENT_SIZE:
        raise ValueError("Feishu event exceeds the reassembly limit")
    if len(parts) == total:
        return b"".join(parts[i] for i in range(total))
    fragments[message_id] = (count, parts)
    if len(fragments) > 8:
        fragments.popitem(last=False)
    return None


class FeishuAdapter(ChannelAdapter):
    channel_type = ChannelType.FEISHU

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._tenant_token = ""
        self._refresh_at = 0.0
        self._token_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._bot_open_id = ""
        self._running = False
        self._connected = False
        self._last_error: str | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._ping_interval = 120.0
        self._reconnect_interval = 120.0

    @property
    def _base(self) -> str:
        return _LARK_ROOT if self._settings.feishu_domain == "lark" else _FEISHU_ROOT

    def _http(self, url: str) -> httpx.AsyncClient:
        kwargs = self._proxy_manager.httpx_client_kwargs("feishu", target_url=url)
        proxy = kwargs["proxy"]
        client = self._clients.get(proxy)
        if client is None or client.is_closed:
            client = self._clients[proxy] = httpx.AsyncClient(**kwargs)
        return client

    async def _request(
        self, method: str, path: str, operation: str, **kwargs: Any
    ) -> httpx.Response:
        url = f"{self._base}{path}"
        try:
            response = await self._http(url).request(method, url, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL, ImportError, ValueError) as exc:
            raise _FeishuError(f"Feishu {operation} failed ({type(exc).__name__})") from None
        if not response.is_success:
            raise _FeishuError(f"Feishu {operation}: HTTP {response.status_code}")
        return response

    async def _request_json(
        self, method: str, path: str, operation: str, **kwargs: Any
    ) -> dict[str, Any]:
        response = await self._request(method, path, operation, **kwargs)
        payload = _json_object(response.content)
        if payload is None or type(code := payload.get("code", 0)) is not int:
            raise _FeishuError(f"Feishu {operation}: invalid response")
        if code:
            raise _FeishuError(f"Feishu {operation}: code {code}")
        return payload

    async def _get_tenant_token(self) -> str:
        async with self._token_lock:
            if self._tenant_token and monotonic() < self._refresh_at:
                return self._tenant_token
            if not self._settings.feishu_app_id or not self._settings.feishu_app_secret:
                raise _FeishuError("Feishu credentials are not configured")
            payload = await self._request_json(
                "POST",
                "/open-apis/auth/v3/tenant_access_token/internal",
                "tenant token",
                json={
                    "app_id": self._settings.feishu_app_id,
                    "app_secret": self._settings.feishu_app_secret,
                },
            )
            token = _string(payload.get("tenant_access_token"))
            expires_in = _positive_interval(payload.get("expire"), 0.0)
            if not token or not expires_in:
                raise _FeishuError("Feishu tenant token: invalid response")
            self._tenant_token = token
            self._refresh_at = monotonic() + max(0.0, expires_in - 120.0)
            return token

    async def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self._get_tenant_token()}"}

    async def _api(self, method: str, path: str, operation: str, **kwargs: Any) -> dict[str, Any]:
        return await self._request_json(
            method,
            path,
            operation,
            headers=await self._auth_headers(),
            **kwargs,
        )

    async def _identify_bot(self) -> None:
        payload = await self._api("GET", "/open-apis/bot/v3/info", "bot info")
        data = _object(payload.get("data"))
        bot = _object(payload.get("bot")) or _object(data.get("bot")) or data
        if not (open_id := _string(bot.get("open_id"))):
            raise _FeishuError("Feishu bot info: no open_id")
        self._bot_open_id = open_id

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._running or not self._settings.feishu_enabled:
                return
            if not self._settings.feishu_app_id or not self._settings.feishu_app_secret:
                self._last_error = "Feishu credentials are not configured"
                return
            self._running = True
            await self._start_receiver()

    async def _start_receiver(self) -> None:
        self._last_error = None
        if self._settings.feishu_mode == "webhook":
            try:
                await self._identify_bot()
            except (_FeishuError, ProxyRequiredError) as exc:
                self._connection_error(exc)
            else:
                self._connected = True
        elif self._settings.feishu_mode == "long_connection":
            self._ws_task = asyncio.create_task(self._long_connection_loop())
        else:
            self._last_error = "Invalid Feishu receive mode"

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._running = False
            await self._stop_receiver()
            tasks = self._inbound_tasks - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._tenant_token = self._bot_open_id = ""

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            await self._stop_receiver()
            await self._close_clients()
            if self._running and self._settings.feishu_enabled:
                await self._start_receiver()

    async def _stop_receiver(self) -> None:
        self._connected = False
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _close_clients(self) -> None:
        clients, self._clients = self._clients, {}
        await asyncio.gather(*(client.aclose() for client in clients.values()))

    def _connection_error(self, exc: Exception) -> None:
        if isinstance(exc, ProxyRequiredError):
            detail = "Feishu: 仅走代理模式已拦截连接"
        elif isinstance(exc, _FeishuError):
            detail = str(exc)
        elif isinstance(exc, ImportError) and "python-socks" in str(exc):
            detail = "Feishu WebSocket SOCKS proxy requires python-socks[asyncio]"
        else:
            detail = f"Feishu long connection failed ({type(exc).__name__})"
        if detail != self._last_error:
            logger.warning("%s", detail)
        self._last_error = detail

    def status(self) -> ChannelStatus:
        enabled = self._settings.feishu_enabled
        connected = enabled and self._connected
        if not enabled:
            detail = "Disabled"
        elif connected:
            detail = (
                "Webhook 模式已就绪 (/webhooks/feishu)"
                if self._settings.feishu_mode == "webhook"
                else "Feishu long connection established"
            )
        else:
            detail = self._last_error or "Waiting for Feishu"
        return ChannelStatus(
            channel=self.channel_type, enabled=enabled, connected=connected, detail=detail
        )

    def _configure_connection(self, config: dict[str, Any]) -> None:
        self._ping_interval = _positive_interval(config.get("PingInterval"), self._ping_interval)
        self._reconnect_interval = _positive_interval(
            config.get("ReconnectInterval"),
            self._reconnect_interval,
        )

    async def _long_connection_loop(self) -> None:
        delay = 1.0
        while self._running:
            try:
                if not self._bot_open_id:
                    await self._identify_bot()
                payload = await self._request_json(
                    "POST",
                    "/callback/ws/endpoint",
                    "endpoint discovery",
                    headers={"locale": "zh"},
                    json={
                        "AppID": self._settings.feishu_app_id,
                        "AppSecret": self._settings.feishu_app_secret,
                    },
                )
                data = _object(payload.get("data"))
                self._configure_connection(_object(data.get("ClientConfig")))
                await self._run_long_connection(_string(data.get("URL")))
            except (
                _FeishuError,
                ProxyRequiredError,
                OSError,
                WebSocketException,
                ValueError,
                ImportError,
            ) as exc:
                self._connection_error(exc)
            finally:
                if self._connected:
                    delay = self._reconnect_interval
                self._connected = False
            await asyncio.sleep(min(delay, self._reconnect_interval))
            delay = min(delay * 2, self._reconnect_interval)

    async def _run_long_connection(self, url: str) -> None:
        proxy = self._proxy_manager.resolve("feishu", target_url=url)
        peer = parse_uri(url)
        if peer.username is not None or (
            not peer.secure and peer.host not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise _FeishuError("Feishu discovery returned an unsafe WebSocket URL")
        service = int(parse_qs(peer.query).get("service_id", ["0"])[0])
        ping = encode_feishu_frame(FeishuFrame(service=service, headers=(("type", "ping"),)))
        kwargs: dict[str, Any] = {"logger": _WIRE_LOGGER}
        if _WS_SUPPORTS_PROXY:
            kwargs["proxy"] = proxy
        elif proxy is not None:
            raise _FeishuError("Feishu WebSocket proxy requires websockets 15 or newer")
        if proxy is None:
            # Prevent a server redirect from reusing a direct route for another origin.
            kwargs.update(host=peer.host, port=peer.port)
        elif peer.secure:
            kwargs["server_hostname"] = peer.host
        async with websockets.connect(url, **kwargs) as socket:
            self._connected = True
            self._last_error = None

            async def keep_alive() -> None:
                while True:
                    await socket.send(ping)
                    await asyncio.sleep(self._ping_interval)

            task = asyncio.create_task(keep_alive())
            try:
                await self._read_frames(socket)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _read_frames(self, socket: websockets.ClientConnection) -> None:
        fragments: OrderedDict[str, tuple[int, dict[int, bytes]]] = OrderedDict()
        async for raw in socket:
            if not isinstance(raw, bytes):
                continue
            try:
                frame = decode_feishu_frame(raw)
                headers = dict(frame.headers)
                if frame.method == 0 and headers.get("type") == "pong":
                    self._configure_connection(_json_object(frame.payload) or {})
                if frame.method != 1 or headers.get("type") != "event":
                    continue
                payload = _event_bytes(frame, headers, fragments)
            except ValueError:
                logger.debug("Ignoring malformed Feishu frame")
                continue
            if payload is None:
                continue  # A fragmented event is acknowledged once its last part arrives.
            ack = replace(frame, payload=b'{"code":200}')
            await socket.send(encode_feishu_frame(ack))
            if event := _json_object(payload):
                self._queue_event(event)

    async def handle_webhook(
        self, raw_body: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        if not self._settings.feishu_enabled or self._settings.feishu_mode != "webhook":
            return 404, {"error": "webhook disabled"}
        payload = _json_object(raw_body)
        if payload is None:
            return 400, {"error": "invalid payload"}
        encrypt_key = self._settings.feishu_encrypt_key
        verification = self._settings.feishu_verification_token
        normalized = {name.lower(): value for name, value in headers.items()}
        signed = False
        if encrypt_key and "x-lark-signature" in normalized:
            timestamp = normalized.get("x-lark-request-timestamp", "")
            nonce = normalized.get("x-lark-request-nonce", "")
            digest = hashlib.sha256((timestamp + nonce + encrypt_key).encode() + raw_body)
            signed = bool(timestamp and nonce) and hmac.compare_digest(
                digest.hexdigest().encode(),
                normalized["x-lark-signature"].encode(),
            )
            if not signed:
                return 401, {"error": "invalid signature"}
        if "encrypt" in payload:
            if not encrypt_key:
                return 400, {"error": "invalid payload"}
            try:
                payload = _decrypt_event(_string(payload["encrypt"]), encrypt_key)
            except ValueError:
                payload = None
            if payload is None:
                # Unsigned decryption failures share the authentication failure response.
                if signed:
                    return 400, {"error": "invalid payload"}
                return 401, {"error": "invalid token" if verification else "invalid signature"}

        header = _object(payload.get("header"))
        if verification:
            token = _string(payload.get("token") or header.get("token"))
            if not hmac.compare_digest(token.encode(errors="surrogatepass"), verification.encode()):
                return 401, {"error": "invalid token"}
        if payload.get("type") == "url_verification":
            if not (challenge := _string(payload.get("challenge"))):
                return 400, {"error": "invalid challenge"}
            return 200, {"challenge": challenge}
        if header.get("event_type") == _MESSAGE_EVENT:
            if not verification and not signed:
                return 401, {"error": "invalid signature" if encrypt_key else "invalid token"}
            self._queue_event(payload)
        return 200, {"ok": True}

    def _queue_event(self, payload: dict[str, Any]) -> None:
        if _object(payload.get("header")).get("event_type") == _MESSAGE_EVENT:
            task = asyncio.create_task(self._handle_event_payload(payload))
            self._inbound_tasks.add(task)
            task.add_done_callback(self._inbound_tasks.discard)

    def _duplicate(self, event_id: str, message_id: str) -> bool:
        keys = [
            (kind, value) for kind, value in (("event", event_id), ("message", message_id)) if value
        ]
        duplicate = any(key in self._seen for key in keys)
        for key in keys:
            self._seen[key] = None
            self._seen.move_to_end(key)
        while len(self._seen) > 500:
            self._seen.popitem(last=False)
        return duplicate

    async def _handle_event_payload(self, payload: dict[str, Any]) -> None:
        header = _object(payload.get("header"))
        if header.get("event_type") != _MESSAGE_EVENT:
            return
        event = _object(payload.get("event"))
        sender = _object(event.get("sender"))
        sender_id = _object(sender.get("sender_id"))
        open_id = _string(sender_id.get("open_id"))
        if sender.get("sender_type") == "app" or (open_id and open_id == self._bot_open_id):
            return
        message = _object(event.get("message"))
        chat_id = _string(message.get("chat_id"))
        user_id = open_id or _string(sender_id.get("user_id"))
        message_id = _string(message.get("message_id"))
        if not chat_id or not user_id or not message_id:
            return
        if self._duplicate(_string(header.get("event_id")), message_id):
            return

        private = message.get("chat_type") == "p2p"
        mentioned = private or bool(
            self._bot_open_id
            and any(
                _object(_object(item).get("id")).get("open_id") == self._bot_open_id
                for item in _items(message.get("mentions"))
            )
        )
        message_type = _string(message.get("message_type"))
        content = _json_object(message.get("content")) or {}
        text = ""
        resources: list[tuple[str, AttachmentKind, str]] = []
        if message_type == "text":
            text = _string(content.get("text"))
        elif message_type == "post":
            text, images, post_mentioned = _post_content(content, self._bot_open_id)
            mentioned |= post_mentioned
            resources.extend((key, AttachmentKind.IMAGE, "") for key in images)
        elif kind := _RESOURCE_KINDS.get(message_type):
            if key := _string(
                content.get("image_key" if kind == AttachmentKind.IMAGE else "file_key")
            ):
                resources.append((key, kind, _string(content.get("file_name"))))
        mentioned |= not self._bot_open_id and "@_user_" in text
        text = _MENTION.sub("", text).strip()

        attachments = []
        for key, kind, filename in resources:
            try:
                attachments.append(await self._download_resource(message_id, key, kind, filename))
            except (_FeishuError, ProxyRequiredError, OSError, ValueError) as exc:
                logger.warning("Feishu resource skipped (%s)", type(exc).__name__)
        raw = {**payload, "header": {key: value for key, value in header.items() if key != "token"}}
        raw.pop("token", None)
        try:
            await self.emit_inbound(
                InboundMessage(
                    channel=self.channel_type,
                    chat_id=chat_id,
                    user_id=user_id,
                    scope=ChatScope.PRIVATE if private else ChatScope.GROUP,
                    message_id=message_id,
                    thread_id=_string(message.get("thread_id")) or None,
                    reply_to_message_id=_string(message.get("parent_id")) or None,
                    text=text,
                    attachments=attachments,
                    mentioned_bot=mentioned,
                    is_voice_input=message_type == "audio" and bool(attachments),
                    raw=raw,
                )
            )
        except Exception as exc:
            logger.warning("Feishu inbound handler failed (%s)", type(exc).__name__)

    async def _download_resource(
        self, message_id: str, key: str, kind: AttachmentKind, filename: str
    ) -> Attachment:
        resource = f"{_IM}/messages/{quote(message_id, safe='')}/resources/{quote(key, safe='')}"
        response = await self._request(
            "GET",
            resource,
            "download resource",
            headers=await self._auth_headers(),
            params={"type": "image" if kind == AttachmentKind.IMAGE else "file"},
        )
        disposition = Message()
        disposition["Content-Disposition"] = response.headers.get("content-disposition", "")
        name = _filename(filename or disposition.get_filename() or key)
        mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if mime in ("", "application/octet-stream"):
            mime = mimetypes.guess_type(name)[0] or mime or "application/octet-stream"
        suffix = Path(name).suffix.lower() or mimetypes.guess_extension(mime) or ".bin"
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            suffix = ".bin"
        folder = self._settings.media_dir
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid4().hex}{suffix}"
        await asyncio.to_thread(path.write_bytes, response.content)
        return Attachment(
            kind=kind,
            filename=name,
            mime_type=mime,
            local_path=str(path),
            size_bytes=len(response.content),
            source_ref=key,
        )

    async def send(self, message: OutboundMessage) -> str | None:
        first_id = None
        if reply_to := message.reply_to_message_id:
            path = f"{_IM}/messages/{quote(reply_to, safe='')}/reply"
            recipient = {"reply_in_thread": True} if message.thread_id else {}
            query = {}
        else:
            path = f"{_IM}/messages"
            recipient = {"receive_id": message.chat_id}
            prefix = message.chat_id[:3]
            default_type = "chat_id" if message.scope == ChatScope.GROUP else "open_id"
            receive_id_type = {"oc_": "chat_id", "ou_": "open_id", "on_": "union_id"}.get(
                prefix,
                default_type,
            )
            query = {"receive_id_type": receive_id_type}

        async def post_message(message_type: str, content: dict[str, str]) -> None:
            nonlocal first_id
            result = await self._api(
                "POST",
                path,
                "send message",
                params=query,
                json={
                    **recipient,
                    "msg_type": message_type,
                    "content": json.dumps(content, ensure_ascii=False),
                },
            )
            first_id = first_id or _string(_object(result.get("data")).get("message_id")) or None

        for chunk in split_message(message.text, 3800):
            if chunk.strip():
                await post_message("text", {"text": chunk})
        for attachment in message.attachments:
            msg_type, key = await self._upload_attachment(attachment)
            await post_message(msg_type, {f"{msg_type}_key": key})
        return first_id

    async def _upload_attachment(self, attachment: Attachment) -> tuple[str, str]:
        image = attachment.kind == AttachmentKind.IMAGE
        kind = "image" if image else "file"
        path = Path(attachment.local_path) if attachment.local_path else None
        name = attachment.filename
        if name == "attachment" and path is not None:
            name = path.name
        name = _filename(name)
        mime = mimetypes.guess_type(name)[0] or attachment.mime_type
        data = {"image_type": "message"} if image else {"file_type": "stream", "file_name": name}
        try:
            if path is not None and path.is_file():
                with path.open("rb") as content:
                    result = await self._api(
                        "POST",
                        f"{_IM}/{kind}s",
                        f"upload {kind}",
                        data=data,
                        files={kind: (name, content, mime)},
                    )
            elif attachment.data_b64:
                binary = base64.b64decode(attachment.data_b64, validate=True)
                result = await self._api(
                    "POST",
                    f"{_IM}/{kind}s",
                    f"upload {kind}",
                    data=data,
                    files={kind: (name, binary, mime)},
                )
            else:
                raise _FeishuError("Feishu attachment has no local or base64 content")
        except (OSError, ValueError) as exc:
            raise _FeishuError(
                f"Feishu attachment could not be read ({type(exc).__name__})"
            ) from None
        key = _string(_object(result.get("data")).get(f"{kind}_key"))
        if not key:
            raise _FeishuError(f"Feishu upload {kind}: no {kind}_key")
        return kind, key

    async def set_reaction(
        self,
        chat_id: str,
        message_id: str,
        emoji: str | None,
        *,
        scope: ChatScope = ChatScope.PRIVATE,
    ) -> bool:
        if emoji is None or emoji not in _REACTIONS:
            return False
        try:
            await self._api(
                "POST",
                f"{_IM}/messages/{quote(message_id, safe='')}/reactions",
                "add reaction",
                json={"reaction_type": {"emoji_type": _REACTIONS[emoji]}},
            )
        except (_FeishuError, ProxyRequiredError):
            return False
        return True
