"""Official QQ Bot OpenAPI v2 and Gateway / Ed25519 webhook adapter."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import math
import mimetypes
import re
from collections import OrderedDict
from inspect import signature
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit
from uuid import uuid4

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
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
# websockets DEBUG traces contain the Identify/Resume access token.
_WIRE_LOGGER = logging.Logger(f"{__name__}.wire", level=logging.CRITICAL + 1)
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
_API_ROOT = "https://api.sgroup.qq.com"
_SANDBOX_ROOT = "https://sandbox.api.sgroup.qq.com"
_INTENTS = (1 << 25) | (1 << 30)
_MESSAGE_EVENTS = ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE")
_LEADING_MENTION = re.compile(r"^(?:<@!?[^<>\s]+>|@bot(?=\W|$))\s*", re.IGNORECASE)
_CDN_DOMAINS = ("qq.com", "qq.com.cn", "qpic.cn", "qlogo.cn", "gtimg.cn", "gtimg.com")
_DOWNLOAD_LIMIT = 20 * 1024 * 1024
_UPLOAD_LIMIT = 5 * 1024 * 1024
_REPLY_WINDOW = 3600.0  # QQ accepts passive replies for up to 60 minutes.


class _QQBotError(RuntimeError):
    """An error safe to report without including the remote body or URL."""


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _json_object(raw: str | bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _filename(name: str) -> str:
    basename = name.replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "_", basename).strip(" .") or "attachment"


def _public_http_url(url: str) -> bool:
    if "\\" in url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or parts.username is not None or not host:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".localhost", ".local", ".internal"))


def _cdn_url(url: str) -> bool:
    if not _public_http_url(url):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    return (
        parts.scheme == "https"
        and parts.port in (None, 443)
        and any(host == domain or host.endswith(f".{domain}") for domain in _CDN_DOMAINS)
    )


class QQBotAdapter(ChannelAdapter):
    channel_type = ChannelType.QQ_BOT

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._access_token = ""
        self._refresh_at = 0.0
        self._token_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._running = False
        self._connected = False
        self._last_error: str | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._session_id = ""
        self._sequence: int | None = None
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._reply_sequences: OrderedDict[str, tuple[float, int]] = OrderedDict()

    @property
    def _api_base(self) -> str:
        return _SANDBOX_ROOT if self._settings.qq_bot_sandbox else _API_ROOT

    def _http(self, url: str) -> httpx.AsyncClient:
        kwargs = self._proxy_manager.httpx_client_kwargs("qq_bot", target_url=url)
        proxy = kwargs["proxy"]
        client = self._clients.get(proxy)
        if client is None or client.is_closed:
            client = self._clients[proxy] = httpx.AsyncClient(**kwargs)
        return client

    async def _request_json(
        self, method: str, url: str, operation: str, **kwargs: Any
    ) -> dict[str, Any]:
        try:
            response = await self._http(url).request(method, url, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL, ImportError, ValueError) as exc:
            raise _QQBotError(f"QQ Bot {operation} failed ({type(exc).__name__})") from None
        if not response.is_success:
            raise _QQBotError(f"QQ Bot {operation}: HTTP {response.status_code}")
        payload = _json_object(response.content)
        if payload is None:
            raise _QQBotError(f"QQ Bot {operation}: invalid response")
        if type(code := payload.get("code")) is int and code != 0:
            raise _QQBotError(f"QQ Bot {operation}: code {code}")
        return payload

    async def _get_access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if not force and self._access_token and monotonic() < self._refresh_at:
                return self._access_token
            if not self._settings.qq_bot_app_id or not self._settings.qq_bot_client_secret:
                raise _QQBotError("QQ Bot credentials are not configured")
            payload = await self._request_json(
                "POST",
                _TOKEN_URL,
                "token",
                json={
                    "appId": self._settings.qq_bot_app_id,
                    "clientSecret": self._settings.qq_bot_client_secret,
                },
            )
            token = _string(payload.get("access_token"))
            try:
                expires_in = float(payload["expires_in"])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise _QQBotError("QQ Bot token: invalid expiry") from None
            if not token or not math.isfinite(expires_in) or expires_in <= 0:
                raise _QQBotError("QQ Bot token: invalid response")
            self._access_token = token
            self._refresh_at = monotonic() + max(0.0, expires_in - 60.0)
            return token

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._running or not self._settings.qq_bot_enabled:
                return
            if not self._settings.qq_bot_app_id or not self._settings.qq_bot_client_secret:
                self._last_error = "QQ Bot credentials are not configured"
                return
            self._running = True
            await self._start_receiver()

    async def _start_receiver(self) -> None:
        self._last_error = None
        if self._settings.qq_bot_mode == "webhook":
            try:
                await self._get_access_token(force=True)
            except (_QQBotError, ProxyRequiredError) as exc:
                self._connection_error(exc)
            else:
                self._connected = True
        elif self._settings.qq_bot_mode == "websocket":
            self._ws_task = asyncio.create_task(self._gateway_loop())
        else:
            self._last_error = "Invalid QQ Bot receive mode"

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._running = False
            await self._stop_receiver()
            tasks = self._inbound_tasks - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close_clients()
            self._access_token = ""
            self._session_id, self._sequence = "", None

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            await self._stop_receiver()
            await self._close_clients()
            if self._running and self._settings.qq_bot_enabled:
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
            detail = "QQ Bot: 仅走代理模式已拦截连接"
        elif isinstance(exc, _QQBotError):
            detail = str(exc)
        elif isinstance(exc, ImportError) and "python-socks" in str(exc):
            detail = "QQ Bot WebSocket SOCKS proxy requires python-socks[asyncio]"
        else:
            detail = f"QQ Bot Gateway connection failed ({type(exc).__name__})"
        if detail != self._last_error:
            logger.warning("%s", detail)
        self._last_error = detail

    def status(self) -> ChannelStatus:
        enabled = self._settings.qq_bot_enabled
        connected = enabled and self._connected
        if not enabled:
            detail = "Disabled"
        elif connected:
            detail = (
                "Webhook 模式已就绪 (/webhooks/qq-bot)"
                if self._settings.qq_bot_mode == "webhook"
                else "QQ Bot Gateway connected"
            )
        else:
            detail = self._last_error or "Waiting for QQ Bot"
        return ChannelStatus(
            channel=self.channel_type, enabled=enabled, connected=connected, detail=detail
        )

    async def _gateway_loop(self) -> None:
        delay = 1.0
        while self._running:
            try:
                token = f"QQBot {await self._get_access_token()}"
                gateway = await self._request_json(
                    "GET",
                    f"{self._api_base}/gateway/bot",
                    "gateway discovery",
                    headers={"Authorization": token},
                )
                await self._run_gateway(_string(gateway.get("url")), token)
            except (
                _QQBotError,
                ProxyRequiredError,
                OSError,
                WebSocketException,
                ValueError,
                ImportError,
            ) as exc:
                self._connection_error(exc)
            finally:
                if self._connected:
                    delay = 1.0
                self._connected = False
            await asyncio.sleep(delay)
            delay = min(30.0, delay * 2)

    async def _run_gateway(self, url: str, token: str) -> None:
        proxy = self._proxy_manager.resolve("qq_bot", target_url=url)
        peer = parse_uri(url)
        if peer.username is not None or (
            not peer.secure and peer.host not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise _QQBotError("QQ Bot Gateway returned an unsafe URL")
        kwargs: dict[str, Any] = {"logger": _WIRE_LOGGER, "ping_interval": None}
        if _WS_SUPPORTS_PROXY:
            kwargs["proxy"] = proxy  # None disables websockets' environment proxy discovery.
        elif proxy is not None:
            raise _QQBotError("QQ Bot WebSocket proxy requires websockets 15 or newer")
        if proxy is None:
            # A direct route must not follow a redirect to a different origin.
            kwargs.update(host=peer.host, port=peer.port)
        elif peer.secure:
            kwargs["server_hostname"] = peer.host
        async with websockets.connect(url, **kwargs) as socket:
            await self._read_gateway(socket, token)

    async def _read_gateway(self, socket: websockets.ClientConnection, token: str) -> None:
        hello = _json_object(await asyncio.wait_for(socket.recv(), timeout=10)) or {}
        milliseconds = _object(hello.get("d")).get("heartbeat_interval")
        if (
            hello.get("op") != 10
            or type(milliseconds) not in (int, float)
            or not (0 < milliseconds < math.inf)
        ):
            raise _QQBotError("QQ Bot Gateway: invalid Hello")
        interval = milliseconds / 1000
        if self._session_id and self._sequence is not None:
            op, identify = 6, {"session_id": self._session_id, "seq": self._sequence}
        else:
            op, identify = 2, {"intents": _INTENTS, "shard": [0, 1]}
        await socket.send(json.dumps({"op": op, "d": {"token": token, **identify}}))

        awaiting_ack = False

        async def heartbeat() -> None:
            nonlocal awaiting_ack
            awaiting_ack = True
            await socket.send(json.dumps({"op": 1, "d": self._sequence}))

        async def keep_alive() -> None:
            while True:
                await asyncio.sleep(interval)
                if awaiting_ack:
                    await socket.close(code=4000, reason="QQ Bot heartbeat timeout")
                    return
                await heartbeat()

        task = asyncio.create_task(keep_alive())
        try:
            async for raw in socket:
                frame = _json_object(raw) or {}
                op = frame.get("op")
                if op == 0:
                    if type(seq := frame.get("s")) is int:
                        self._sequence = seq
                    event = frame.get("t")
                    if event == "READY":
                        self._session_id = _string(_object(frame.get("d")).get("session_id"))
                    if event in ("READY", "RESUMED") or event in _MESSAGE_EVENTS:
                        self._connected = True
                        self._last_error = None
                    self._queue_dispatch(frame)
                elif op == 11:
                    awaiting_ack = False
                elif op == 1:
                    await heartbeat()
                elif op in (7, 9):
                    if op == 9 and frame.get("d") is not True:
                        self._session_id, self._sequence = "", None
                    return
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def handle_webhook(
        self, raw_body: bytes, headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        if not self._settings.qq_bot_enabled or self._settings.qq_bot_mode != "webhook":
            return 404, {"error": "webhook disabled"}
        payload = _json_object(raw_body)
        if payload is None:
            return 400, {"error": "invalid payload"}
        secret = self._settings.qq_bot_client_secret.encode("utf-8")
        if not secret:
            return 401, {"error": "invalid signature"}
        seed = (secret * ((32 + len(secret) - 1) // len(secret)))[:32]
        key = Ed25519PrivateKey.from_private_bytes(seed)

        if payload.get("op") == 13:
            challenge = _object(payload.get("d"))
            plain_token = _string(challenge.get("plain_token"))
            event_ts = _string(challenge.get("event_ts"))
            if not plain_token or not event_ts:
                return 400, {"error": "invalid challenge"}
            try:
                challenge_bytes = (event_ts + plain_token).encode("utf-8")
            except UnicodeError:
                return 400, {"error": "invalid challenge"}
            signature_hex = key.sign(challenge_bytes).hex()
            return 200, {"plain_token": plain_token, "signature": signature_hex}
        if payload.get("op") != 0:
            return 400, {"error": "unsupported opcode"}

        normalized = {name.lower(): value for name, value in headers.items()}
        timestamp = normalized.get("x-signature-timestamp", "")
        try:
            sig = bytes.fromhex(normalized.get("x-signature-ed25519", ""))
            if not timestamp:
                return 401, {"error": "invalid signature"}
            key.public_key().verify(sig, timestamp.encode("utf-8") + raw_body)
        except (InvalidSignature, ValueError):
            return 401, {"error": "invalid signature"}
        self._queue_dispatch(payload)
        return 200, {"op": 12, "d": 0}

    def _queue_dispatch(self, payload: dict[str, Any]) -> None:
        if payload.get("t") in _MESSAGE_EVENTS:
            task = asyncio.create_task(self._handle_dispatch(payload))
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

    async def _handle_dispatch(self, payload: dict[str, Any]) -> None:
        data = _object(payload.get("d"))
        author = _object(data.get("author"))
        group = payload.get("t") == "GROUP_AT_MESSAGE_CREATE"
        user_id = _string(author.get("member_openid" if group else "user_openid"))
        chat_id = _string(data.get("group_openid")) if group else user_id
        message_id = _string(data.get("id") or data.get("msg_id"))
        if not user_id or not chat_id or author.get("bot") is True:
            return
        if self._duplicate(_string(payload.get("id") or payload.get("event_id")), message_id):
            return
        text = _string(data.get("content")).strip()
        if group:
            text = _LEADING_MENTION.sub("", text, count=1).strip()

        attachments = []
        if isinstance(items := data.get("attachments"), list):
            for item in items:
                try:
                    attachment = await self._download_attachment(_object(item))
                except (
                    httpx.HTTPError,
                    httpx.InvalidURL,
                    ImportError,
                    OSError,
                    ProxyRequiredError,
                    ValueError,
                ) as exc:
                    logger.warning("QQ Bot attachment skipped (%s)", type(exc).__name__)
                else:
                    if attachment is not None:
                        attachments.append(attachment)
        try:
            await self.emit_inbound(
                InboundMessage(
                    channel=self.channel_type,
                    chat_id=chat_id,
                    user_id=user_id,
                    user_name=_string(author.get("member_nickname") or author.get("username")),
                    scope=ChatScope.GROUP if group else ChatScope.PRIVATE,
                    message_id=message_id,
                    text=text,
                    attachments=attachments,
                    mentioned_bot=True,
                    raw=payload,
                )
            )
        except Exception as exc:
            logger.warning("QQ Bot inbound handler failed (%s)", type(exc).__name__)

    async def _download_attachment(self, item: dict[str, Any]) -> Attachment | None:
        url = _string(item.get("url"))
        if url.startswith("//"):
            url = f"https:{url}"
        if not _cdn_url(url):
            return None
        size = item.get("size")
        if isinstance(size, (int, float)) and size > _DOWNLOAD_LIMIT:
            return None

        for _ in range(4):
            async with self._http(url).stream(
                "GET", url, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.is_redirect and "location" in response.headers:
                    target = urljoin(url, response.headers["location"])
                    if not _cdn_url(target):
                        return None
                    url = target
                    continue
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    return None
                if int(response.headers.get("content-length", "0")) > _DOWNLOAD_LIMIT:
                    return None
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > _DOWNLOAD_LIMIT:
                        return None
                    content.extend(chunk)
                mime = response.headers.get("content-type", "").partition(";")[0].strip()
                break
        else:
            return None

        name = _filename(_string(item.get("filename")) or unquote(urlsplit(url).path))
        declared = _string(item.get("content_type")).partition(";")[0]
        mime = (
            (declared if "/" in declared else "")
            or (mime if mime != "application/octet-stream" else "")
            or mimetypes.guess_type(name)[0]
            or "application/octet-stream"
        ).lower()
        suffix = Path(name).suffix.lower() or mimetypes.guess_extension(mime) or ".bin"
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            suffix = ".bin"
        folder = self._settings.media_dir
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid4().hex}{suffix}"
        await asyncio.to_thread(path.write_bytes, content)
        kind = {
            "image": AttachmentKind.IMAGE,
            "video": AttachmentKind.VIDEO,
            "audio": AttachmentKind.AUDIO,
        }.get(mime.partition("/")[0], AttachmentKind.FILE)
        return Attachment(
            kind=kind,
            filename=name,
            mime_type=mime,
            local_path=str(path),
            size_bytes=len(content),
        )

    def _next_reply_sequence(self, message_id: str) -> int:
        now = monotonic()
        while self._reply_sequences and next(iter(self._reply_sequences.values()))[0] <= now:
            self._reply_sequences.popitem(last=False)
        _, previous = self._reply_sequences.pop(message_id, (0.0, 0))
        sequence = previous + 1
        self._reply_sequences[message_id] = (now + _REPLY_WINDOW, sequence)
        return sequence

    async def _post(self, path: str, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        token = await self._get_access_token()
        return await self._request_json(
            "POST",
            f"{self._api_base}{path}",
            operation,
            headers={"Authorization": f"QQBot {token}"},
            json=body,
        )

    async def send(self, message: OutboundMessage) -> str | None:
        target = "groups" if message.scope == ChatScope.GROUP else "users"
        path = f"/v2/{target}/{quote(message.chat_id, safe='')}"
        first_id = None

        async def post_message(body: dict[str, Any]) -> None:
            nonlocal first_id
            if reply_id := message.reply_to_message_id:
                body.update(msg_id=reply_id, msg_seq=self._next_reply_sequence(reply_id))
            result = await self._post(f"{path}/messages", "send message", body)
            first_id = first_id or _string(result.get("id")) or None

        caption = message.metadata.get("caption") if message.attachments else None
        text = "\n\n".join(part for part in (message.text, _string(caption)) if part.strip())
        for chunk in split_message(text, 1900):
            if chunk.strip():
                await post_message({"content": chunk, "msg_type": 0})
        for attachment in message.attachments:
            if attachment.kind != AttachmentKind.IMAGE:
                note = f"[附件未发送：{_filename(attachment.filename)[:200]}]"
            else:
                try:
                    file_info = await self._upload_image(path, attachment)
                except (_QQBotError, OSError, ValueError) as exc:
                    logger.warning("QQ Bot image upload failed (%s)", type(exc).__name__)
                    note = f"[图片上传失败：{_filename(attachment.filename)[:200]}]"
                else:
                    await post_message(
                        {"content": " ", "msg_type": 7, "media": {"file_info": file_info}}
                    )
                    continue
            await post_message({"content": note, "msg_type": 0})
        return first_id

    async def _upload_image(self, path: str, attachment: Attachment) -> str:
        body: dict[str, Any] = {"file_type": 1, "srv_send_msg": False}
        if attachment.url and _public_http_url(attachment.url):
            body["url"] = attachment.url
        else:
            name = attachment.filename
            if attachment.data_b64:
                if len(attachment.data_b64) > 4 * ((_UPLOAD_LIMIT + 2) // 3):
                    raise _QQBotError("QQ Bot image exceeds the direct-upload limit")
                content = base64.b64decode(attachment.data_b64, validate=True)
            elif attachment.local_path:
                source = Path(attachment.local_path)

                def read_image() -> bytes:
                    with source.open("rb") as file:
                        return file.read(_UPLOAD_LIMIT + 1)

                content = await asyncio.to_thread(read_image)
                if name == "attachment":
                    name = source.name
            else:
                raise _QQBotError("QQ Bot image has no upload source")
            if not content or len(content) > _UPLOAD_LIMIT:
                raise _QQBotError("QQ Bot image has an invalid size for direct upload")
            filename = _filename(name)
            if not Path(filename).suffix:
                filename += mimetypes.guess_extension(attachment.mime_type) or ""
            body["file_name"] = filename
            body["file_data"] = base64.b64encode(content).decode("ascii")
        result = await self._post(f"{path}/files", "upload image", body)
        if not (file_info := _string(result.get("file_info"))):
            raise _QQBotError("QQ Bot upload image: no file_info")
        return file_info
