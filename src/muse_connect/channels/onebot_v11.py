"""QQ messages and actions over a OneBot v11 WebSocket."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import mimetypes
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from datetime import datetime
from inspect import signature
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from uuid import uuid4

import httpx
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio import client as websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

from muse_connect.channels.base import ChannelAdapter
from muse_connect.config import Settings
from muse_connect.models import (
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    ChatScope,
    InboundMessage,
    OutboundMessage,
    utc_now,
)
from muse_connect.proxy import (
    ProxyManager,
    ProxyRequiredError,
    _is_local_service_name,
    _is_loopback_or_private,
)

logger = logging.getLogger(__name__)

_ACTION_TIMEOUT = 15.0
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
_CQ_SEGMENT = re.compile(r"\[CQ:([\w-]+)(,[^\]]*)?\]")
_ATTACHMENT_KINDS = {
    "image": AttachmentKind.IMAGE,
    "record": AttachmentKind.VOICE,
    "video": AttachmentKind.VIDEO,
    "file": AttachmentKind.FILE,
}
_RECENT_FILE_TTL_SEC = 10.0


class _OneBotActionError(RuntimeError):
    def __init__(self, action: str, retcode: int | str, wording: str) -> None:
        super().__init__(f"OneBot action {action} failed (retcode {retcode})")
        self.wording = wording


def _unescape_cq(value: str, *, parameter: bool = False) -> str:
    value = value.replace("&#91;", "[").replace("&#93;", "]")
    if parameter:
        value = value.replace("&#44;", ",")
    return value.replace("&amp;", "&")


def _segments(message: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    if isinstance(message, list):
        for segment in message:
            if isinstance(segment, dict) and isinstance(segment.get("data"), dict):
                yield segment.get("type", ""), segment["data"]
    elif isinstance(message, str):
        end = 0
        for match in _CQ_SEGMENT.finditer(message):
            if match.start() > end:
                yield "text", {"text": _unescape_cq(message[end : match.start()])}
            data = {}
            for pair in (match[2] or "")[1:].split(","):
                key, delimiter, value = pair.partition("=")
                if delimiter:
                    data[key] = _unescape_cq(value, parameter=True)
            yield match[1], data
            end = match.end()
        if end < len(message):
            yield "text", {"text": _unescape_cq(message[end:])}


def _basename(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1]


def _text_segment(text: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": text}}


async def _base64_file(path: Path) -> str:
    content = await asyncio.to_thread(path.read_bytes)
    return f"base64://{base64.b64encode(content).decode('ascii')}"


class OneBotV11Adapter(ChannelAdapter):
    channel_type = ChannelType.QQ

    def __init__(self, settings: Settings, *, proxy_manager: ProxyManager | None = None) -> None:
        super().__init__()
        self._settings = settings
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self.self_id: str | None = None
        self.last_heartbeat: datetime | None = None
        self._websocket: Any = None
        self._send_frame: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any] | None]] = {}
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._forward_task: asyncio.Task[None] | None = None
        self._reverse_handshake = asyncio.Lock()
        self._last_error: str | None = None
        self._recent_files: OrderedDict[tuple[str, str, int | None], float] = OrderedDict()

    async def start(self) -> None:
        if (
            self._settings.onebot_enabled
            and self._settings.onebot_mode == "forward"
            and (self._forward_task is None or self._forward_task.done())
        ):
            self._forward_task = asyncio.create_task(self._connect_forward())

    async def stop(self) -> None:
        forward_task, self._forward_task = self._forward_task, None
        if forward_task is not None:
            forward_task.cancel()
            with suppress(asyncio.CancelledError):
                await forward_task

        async with self._reverse_handshake:
            websocket = self._websocket
            if websocket is not None:
                self._detach(websocket)
                with suppress(WebSocketDisconnect, RuntimeError):
                    await websocket.close(code=1001)

        tasks = tuple(self._inbound_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _authorized(self, websocket: Any) -> bool:
        token = self._settings.onebot_access_token.encode()
        if not token:
            return True
        scheme, _, bearer = websocket.headers.get("authorization", "").partition(" ")
        query_token = websocket.query_params.get("access_token", "")
        return (
            scheme.lower() == "bearer" and hmac.compare_digest(bearer.strip().encode(), token)
        ) or hmac.compare_digest(query_token.encode(), token)

    async def handle_reverse_ws(self, websocket: Any) -> None:
        if (
            not self._settings.onebot_enabled
            or self._settings.onebot_mode != "reverse"
            or not self._authorized(websocket)
        ):
            await websocket.close(code=1008)
            return
        if websocket.headers.get("x-client-role", "universal").lower() != "universal":
            await websocket.close(
                code=1008, reason="A combined event and action WebSocket is required"
            )
            return

        async with self._reverse_handshake:
            if self._websocket is not None:
                await websocket.close(code=1013)
                return
            await websocket.accept()
            self._attach(websocket, websocket.send_json, websocket.headers.get("x-self-id"))

        # A local path gives the relay read access on this host. Trust it only for
        # authenticated or loopback reverse connections, and configured forward peers.
        allow_local = bool(self._settings.onebot_access_token) or getattr(
            getattr(websocket, "client", None), "host", None
        ) in {"127.0.0.1", "::1"}
        try:
            await self._read_frames(websocket, websocket.receive_text, allow_local=allow_local)
        finally:
            self._detach(websocket)

    @staticmethod
    def _local_forward_host(host: str) -> bool:
        # A configured single-label relay (e.g. napcat) is a Docker/LAN endpoint.
        return _is_loopback_or_private(host) or _is_local_service_name(host)

    def _forward_proxy(self, host: str) -> str | None:
        if self._local_forward_host(host):
            return None
        return self._proxy_manager.resolve(
            "onebot_media", target_url=self._settings.onebot_forward_ws_url
        )

    async def reload_proxy(self, _config: Any = None) -> None:
        task = self._forward_task
        if task is None:
            return
        host = urlsplit(self._settings.onebot_forward_ws_url).hostname or ""
        if self._local_forward_host(host):
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if self._forward_task is task:
            await self.start()

    async def _connect_forward(self) -> None:
        url = self._settings.onebot_forward_ws_url
        token = self._settings.onebot_access_token
        headers = {"Authorization": f"Bearer {token}"} if token else None
        delay = 1.0
        while True:
            try:
                host = urlsplit(url).hostname or ""
                proxy = self._forward_proxy(host)
                kwargs: dict[str, Any] = {"additional_headers": headers}
                if _WS_SUPPORTS_PROXY:
                    kwargs["proxy"] = proxy
                elif proxy is not None:
                    raise ProxyRequiredError("当前 WebSocket 版本不支持代理，已拦截 OneBot 连接。")
                if proxy is None and host:
                    # websockets rejects cross-origin redirects with an explicit host.
                    kwargs["host"] = host
                async with websockets.connect(url, **kwargs) as websocket:

                    async def send_frame(
                        frame: dict[str, Any], *, socket=websocket, peer=host, route=proxy
                    ) -> None:
                        if self._forward_proxy(peer) != route:
                            raise ConnectionError("OneBot forward proxy changed; reconnecting")
                        await socket.send(json.dumps(frame, ensure_ascii=False))

                    delay = 1.0
                    self._attach(websocket, send_frame)
                    try:
                        await self._read_frames(websocket, websocket.recv, allow_local=True)
                    finally:
                        self._detach(websocket)
            except ProxyRequiredError as exc:
                self._last_error = str(exc)
            except (OSError, WebSocketException, ValueError, ImportError) as exc:
                self._last_error = f"Forward WS connection failed ({type(exc).__name__})"
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    def _attach(
        self,
        websocket: Any,
        send_frame: Callable[[dict[str, Any]], Awaitable[None]],
        self_id: str | None = None,
    ) -> None:
        self._websocket = websocket
        self._send_frame = send_frame
        self.self_id = self_id
        self.last_heartbeat = None
        self._last_error = None

    def _detach(self, websocket: Any) -> None:
        if self._websocket is not websocket:
            return
        self._websocket = None
        self._send_frame = None
        for future in self._pending.values():
            if not future.done():
                future.set_result(None)
        self._pending.clear()

    async def _read_frames(
        self,
        websocket: Any,
        receive: Callable[[], Awaitable[str | bytes]],
        *,
        allow_local: bool,
    ) -> None:
        while self._websocket is websocket:
            try:
                frame = await receive()
            except (WebSocketDisconnect, ConnectionClosed):
                return
            if self._websocket is not websocket:
                return
            try:
                payload = json.loads(frame)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue

            if "echo" in payload:
                future = self._pending.get(str(payload["echo"]))
                if future is not None and not future.done():
                    future.set_result(payload)
                continue
            if payload.get("self_id") is not None:
                self.self_id = str(payload["self_id"])
            if (
                payload.get("post_type") == "meta_event"
                and payload.get("meta_event_type") == "heartbeat"
            ):
                self.last_heartbeat = utc_now()
            if payload.get("post_type") == "message":
                # Handlers may call an action themselves. Keep reading its echo while they run.
                task = asyncio.create_task(self._handle_message(payload, self.self_id, allow_local))
                self._inbound_tasks.add(task)
                task.add_done_callback(self._inbound_tasks.discard)
            elif payload.get("post_type") == "notice" and payload.get("notice_type") in (
                "offline_file",
                "friend_file",
            ):
                task = asyncio.create_task(self._handle_notice(payload, self.self_id, allow_local))
                self._inbound_tasks.add(task)
                task.add_done_callback(self._inbound_tasks.discard)

    async def _call_action(self, action: str, params: dict[str, Any]) -> Any:
        send_frame = self._send_frame
        if send_frame is None:
            raise ConnectionError("OneBot WebSocket is not connected")

        echo = uuid4().hex
        future: asyncio.Future[dict[str, Any] | None] = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        try:
            async with asyncio.timeout(_ACTION_TIMEOUT):
                await send_frame({"action": action, "params": params, "echo": echo})
                response = await future
        except TimeoutError:
            raise TimeoutError(f"OneBot action {action} timed out") from None
        finally:
            self._pending.pop(echo, None)
            if not future.done():
                future.cancel()

        if response is None:
            raise ConnectionError(f"OneBot disconnected while waiting for {action}")
        code = response.get("retcode", 0)
        if code not in (0, "0") or response.get("status", "ok") != "ok":
            wording = response.get("wording") or response.get("message") or ""
            raise _OneBotActionError(action, code, str(wording))
        return response.get("data")

    def _is_duplicate_private_file(
        self, user_id: str, filename: str, size_bytes: int | None
    ) -> bool:
        now = monotonic()
        while self._recent_files and next(iter(self._recent_files.values())) <= now:
            self._recent_files.popitem(last=False)
        key = (user_id, filename, size_bytes)
        if key in self._recent_files:
            return True
        self._recent_files[key] = now + _RECENT_FILE_TTL_SEC
        if len(self._recent_files) > 128:
            self._recent_files.popitem(last=False)
        return False

    async def _handle_notice(
        self, payload: dict[str, Any], self_id: str | None, allow_local: bool
    ) -> None:
        user_id = payload.get("user_id")
        file_info = payload.get("file")
        if user_id is None or str(user_id) == self_id or not isinstance(file_info, dict):
            return
        try:
            attachment = await self._receive_attachment(
                "file",
                file_info,
                allow_local,
                scope="private",
                chat_id=str(user_id),
            )
            if attachment is None:
                return
            if self._is_duplicate_private_file(
                str(user_id), attachment.filename, attachment.size_bytes
            ):
                return
            await self.emit_inbound(
                InboundMessage(
                    channel=self.channel_type,
                    chat_id=str(user_id),
                    user_id=str(user_id),
                    user_name="",
                    scope=ChatScope.PRIVATE,
                    message_id=str(payload.get("message_id", "")),
                    text="",
                    attachments=[attachment],
                    mentioned_bot=False,
                    is_voice_input=False,
                    raw=payload,
                )
            )
        except Exception:
            logger.exception("Error processing OneBot notice")

    async def _handle_message(
        self, payload: dict[str, Any], self_id: str | None, allow_local: bool
    ) -> None:
        scope = payload.get("message_type")
        user_id = payload.get("user_id")
        if scope not in ("private", "group") or user_id is None or str(user_id) == self_id:
            return
        chat_id = payload.get("group_id") if scope == "group" else user_id
        if chat_id is None:
            return

        text: list[str] = []
        attachments: list[Attachment] = []
        mentioned = voice_input = False
        try:
            for segment, data in _segments(payload.get("message", payload.get("raw_message", ""))):
                if segment == "text":
                    text.append(data.get("text") or "")
                elif segment == "at":
                    target = str(data.get("qq", ""))
                    mentioned |= target != "all" and target == self_id
                elif segment in _ATTACHMENT_KINDS:
                    voice_input |= segment == "record"
                    attachment = await self._receive_attachment(
                        segment,
                        data,
                        allow_local,
                        scope=scope,
                        chat_id=str(chat_id),
                    )
                    if attachment is not None:
                        if (
                            scope == "private"
                            and segment == "file"
                            and self._is_duplicate_private_file(
                                str(user_id), attachment.filename, attachment.size_bytes
                            )
                        ):
                            continue
                        attachments.append(attachment)
            if not text and not attachments and not voice_input:
                return
            sender = payload.get("sender") or {}
            await self.emit_inbound(
                InboundMessage(
                    channel=self.channel_type,
                    chat_id=str(chat_id),
                    user_id=str(user_id),
                    user_name=sender.get("card") or sender.get("nickname") or "",
                    scope=ChatScope(scope),
                    message_id=str(payload.get("message_id", "")),
                    text="".join(text).strip(),
                    attachments=attachments,
                    mentioned_bot=mentioned,
                    is_voice_input=voice_input,
                    raw=payload,
                )
            )
        except Exception:
            logger.exception("Error processing OneBot message")

    async def _download_url(self, url: str) -> httpx.Response:
        request: httpx.Request | None = None
        cookies: httpx.Cookies | None = None
        for _ in range(21):  # Initial request and HTTPX's default limit of 20 redirects.
            target = str(request.url) if request is not None else url
            kwargs = self._proxy_manager.httpx_client_kwargs(
                "onebot_media", target_url=target, timeout=45.0, follow_redirects=True
            )
            async with httpx.AsyncClient(**kwargs) as client:
                if cookies is not None:
                    client.cookies = cookies
                if request is None:
                    request = client.build_request("GET", target)
                # A local relay may redirect to an external CDN. Resolve each hop
                # before sending, so the CDN never inherits the relay's direct route.
                response = await client.send(request, follow_redirects=False)
                cookies = client.cookies
            request = response.next_request
            if request is None:
                response.raise_for_status()
                return response
        raise httpx.TooManyRedirects("OneBot media redirect limit exceeded", request=request)

    async def _read_attachment_source(
        self, reference: str, allow_local: bool
    ) -> tuple[bytes, str, str] | None:
        if reference.startswith("base64://"):
            return base64.b64decode(reference.removeprefix("base64://"), validate=True), "", ""
        if reference.startswith(("http://", "https://")):
            response = await self._download_url(reference)
            name = _basename(unquote(urlsplit(reference).path))
            return (
                response.content,
                name,
                response.headers.get("content-type", "").partition(";")[0],
            )
        if not allow_local:
            return None
        if reference.startswith("file://"):
            uri = urlsplit(reference)
            if uri.netloc not in ("", "localhost"):
                return None
            reference = url2pathname(uri.path)
        path = Path(reference)
        if path.is_absolute() and not reference.startswith(("//", "\\\\")) and path.is_file():
            return await asyncio.to_thread(path.read_bytes), path.name, ""
        return None

    async def _attachment_bytes(
        self, data: dict[str, Any], allow_local: bool
    ) -> tuple[bytes, str, str, str] | None:
        refs = [data.get(key) for key in ("url", "path", "file")]
        if data.get("base64"):
            refs.append(f"base64://{data['base64']}")
        for reference in refs:
            if not isinstance(reference, str) or not reference:
                continue
            try:
                loaded = await self._read_attachment_source(reference, allow_local)
            except ProxyRequiredError as exc:
                logger.warning("%s", exc)
                continue
            except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
                continue
            if loaded is not None:
                return (*loaded, reference)
        return None

    async def _receive_attachment(
        self,
        segment: str,
        data: dict[str, Any],
        allow_local: bool,
        *,
        scope: str = "private",
        chat_id: str | None = None,
    ) -> Attachment | None:
        loaded = await self._attachment_bytes(data, allow_local)
        file_ref = data.get("file_id") or data.get("id") or data.get("file")
        if loaded is None and isinstance(file_ref, str) and file_ref and "://" not in file_ref:
            attempts: list[tuple[str, dict[str, Any]]] = []
            if segment == "image":
                attempts.append(("get_image", {"file": file_ref}))
            elif segment == "record":
                attempts.append(("get_record", {"file": file_ref, "out_format": "mp3"}))
            else:
                attempts.append(("get_file", {"file_id": file_ref}))
                if scope == "group" and chat_id and chat_id.isdigit():
                    group_params: dict[str, Any] = {
                        "group_id": int(chat_id),
                        "file_id": file_ref,
                    }
                    busid = data.get("busid")
                    if isinstance(busid, int) or (isinstance(busid, str) and busid.isdigit()):
                        group_params["busid"] = int(busid)
                    attempts.append(("get_group_file_url", group_params))
                elif scope == "private":
                    attempts.append(("get_private_file_url", {"file_id": file_ref}))
                attempts.append(("get_file", {"file": file_ref}))
            # Some relays report a file ID before exposing a URL or cache path,
            # or return a container-local path unreadable from MuseConnect's container.
            for action, params in attempts:
                with suppress(RuntimeError, OSError, ConnectionClosed):
                    resolved = await self._call_action(action, params)
                    if isinstance(resolved, dict):
                        merged = {**data, **resolved}
                        loaded = await self._attachment_bytes(merged, allow_local)
                        if loaded is not None:
                            data = merged
                            break
        if loaded is None:
            logger.warning("Could not load OneBot %s attachment", segment)
            return None

        content, source_name, content_type, reference = loaded
        name = data.get("name") or data.get("file_name") or data.get("filename")
        file_name = data.get("file", "")
        if not name and isinstance(file_name, str) and "://" not in file_name:
            name = _basename(file_name)
        filename = _basename(str(name or source_name or segment))
        suffix = Path(filename).suffix or Path(source_name).suffix
        mime_type = str(data.get("mime_type") or content_type)
        if not mime_type or mime_type == "application/octet-stream":
            mime_type = mimetypes.guess_type(f"media{suffix}")[0] or "application/octet-stream"
        suffix = suffix or mimetypes.guess_extension(mime_type) or ".bin"
        if not re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", suffix):
            suffix = ".bin"
        if filename in ("", ".", ".."):
            filename = f"{segment}{suffix}"
        elif not Path(filename).suffix:
            filename += suffix

        media_dir = self._settings.media_dir
        path = media_dir / f"{uuid4().hex}{suffix.lower()}"
        try:
            media_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, content)
        except OSError:
            logger.exception("Could not save OneBot %s attachment", segment)
            return None
        return Attachment(
            kind=_ATTACHMENT_KINDS[segment],
            filename=filename,
            mime_type=mime_type,
            local_path=str(path),
            url=reference if reference.startswith(("https://", "http://")) else None,
            size_bytes=len(content),
            source_ref=file_ref if isinstance(file_ref, str) and "://" not in file_ref else None,
        )

    @staticmethod
    async def _media_source(attachment: Attachment) -> str:
        if attachment.local_path and (path := Path(attachment.local_path)).is_file():
            return await _base64_file(path)
        if attachment.data_b64:
            return f"base64://{attachment.data_b64}"
        if attachment.url:
            return attachment.url
        raise ValueError(f"No media file or URL for {attachment.filename}")

    async def send(self, message: OutboundMessage) -> str | None:
        target = "group" if message.scope == ChatScope.GROUP else "private"
        target_key = "group_id" if target == "group" else "user_id"
        destination = {target_key: int(message.chat_id)}
        segments = [_text_segment(message.text)] if message.text else []
        uploads: list[tuple[Path, str]] = []
        for attachment in message.attachments:
            if attachment.kind in (
                AttachmentKind.IMAGE,
                AttachmentKind.VOICE,
                AttachmentKind.AUDIO,
            ):
                segment = "image" if attachment.kind == AttachmentKind.IMAGE else "record"
                segments.append(
                    {"type": segment, "data": {"file": await self._media_source(attachment)}}
                )
            elif attachment.local_path and (path := Path(attachment.local_path)).is_file():
                uploads.append(
                    (
                        path.resolve(),
                        path.name if attachment.filename == "attachment" else attachment.filename,
                    )
                )
            elif attachment.url:
                segments.append(_text_segment(f"\n文件：{attachment.filename}\n{attachment.url}"))
            else:
                raise ValueError(f"No file or download URL for {attachment.filename}")

        message_id = None
        if segments:
            if message.reply_to_message_id:
                segments.insert(0, {"type": "reply", "data": {"id": message.reply_to_message_id}})
            result = await self._call_action(
                f"send_{target}_msg", {**destination, "message": segments}
            )
            if isinstance(result, dict) and result.get("message_id") is not None:
                message_id = str(result["message_id"])
        for path, name in uploads:
            action = f"upload_{target}_file"
            params = {**destination, "file": str(path), "name": name}
            try:
                result = await self._call_action(action, params)
            except _OneBotActionError as exc:
                if not exc.wording.startswith("识别URL失败"):
                    raise
                # NapCat rejected the path before uploading (e.g. a separate container).
                result = await self._call_action(
                    action, {**params, "file": await _base64_file(path)}
                )
            if (
                message_id is None
                and isinstance(result, dict)
                and result.get("message_id") is not None
            ):
                message_id = str(result["message_id"])
        return message_id

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        await self._call_action("delete_msg", {"message_id": int(message_id)})
        return True

    def status(self) -> ChannelStatus:
        enabled = self._settings.onebot_enabled
        mode = self._settings.onebot_mode
        connected = enabled and self._websocket is not None
        if not enabled:
            detail = "Disabled"
        elif connected:
            detail = f"OneBot {mode} WebSocket connected"
        elif mode == "reverse":
            detail = "Reverse WS listening on /onebot/v11/ws"
        elif mode == "forward":
            detail = self._last_error or "Waiting for forward WebSocket"
        else:
            detail = f"Unsupported OneBot mode: {mode}"
        return ChannelStatus(
            channel=self.channel_type,
            enabled=enabled,
            connected=connected,
            detail=detail,
            extra={
                "mode": mode,
                "self_id": self.self_id,
                "last_heartbeat": self.last_heartbeat.isoformat() if self.last_heartbeat else None,
            },
        )
