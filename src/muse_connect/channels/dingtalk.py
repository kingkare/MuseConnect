"""DingTalk Stream callbacks, session replies, and robot OpenAPI push."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from inspect import signature
from pathlib import Path
from time import monotonic, time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit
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
_OPEN_CONNECTION = f"{_API_ROOT}/gateway/connections/open"
_ROBOT_TOPIC = "/v1.0/im/bot/messages/get"
_TOKEN_HEADER = "x-acs-dingtalk-access-token"
_WS_SUPPORTS_PROXY = "proxy" in signature(websockets.connect).parameters
# Wire-level debug logs contain tickets, signed webhooks, and callback payloads.
_WS_LOG = logging.Logger(f"{__name__}.websocket")
_WS_LOG.disabled = True
_PRIVATE_HTTP = ContextVar("dingtalk_private_http", default=False)
_MEDIA_KINDS = {
    "picture": AttachmentKind.IMAGE,
    "file": AttachmentKind.FILE,
    "audio": AttachmentKind.VOICE,
    "video": AttachmentKind.VIDEO,
}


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
    pass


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
    return name.replace("\\", "/").rsplit("/", 1)[-1]


class DingTalkAdapter(ChannelAdapter):
    channel_type = ChannelType.DINGTALK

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
        self._webhooks: dict[tuple[ChatScope, str], tuple[str, int]] = {}
        self._token_lock = asyncio.Lock()
        self._token = ""
        self._token_expires_at = 0.0
        # HTTPX logs URLs at INFO, including signed session and media URLs.
        for name in ("httpx", "httpcore.http11", "httpcore.http2"):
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
        self, url: str, body: dict[str, Any], *, operation: str, token: str | None = None
    ) -> dict[str, Any]:
        headers = {_TOKEN_HEADER: token} if token else None
        try:
            with _private_http():
                response = await self._client_for(url).post(url, json=body, headers=headers)
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            raise _DingTalkError(f"钉钉{operation}失败（{type(exc).__name__}）。") from None
        if not response.is_success:
            raise _DingTalkError(f"钉钉{operation}失败（HTTP {response.status_code}）。")
        try:
            result = response.json()
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise _DingTalkError(f"钉钉{operation}返回了无效响应。")
        errcode = result.get("errcode", 0)
        if errcode not in (0, "0"):
            code = f"（{errcode}）" if isinstance(errcode, int) else ""
            raise _DingTalkError(f"钉钉{operation}失败{code}。")
        return result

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
            self._token = ""
            self._token_expires_at = 0.0

    async def reload_proxy(self, _config: Any = None) -> None:
        async with self._lifecycle_lock:
            running = self._ws_task is not None and not self._ws_task.done()
            await self._disconnect()
            await self._close_clients()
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

    def _cache_webhook(self, key: tuple[ChatScope, str], data: dict[str, Any]) -> None:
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

    async def _handle_message(self, data: dict[str, Any]) -> None:
        scope = {"1": ChatScope.PRIVATE, "2": ChatScope.GROUP}.get(
            str(data.get("conversationType"))
        )
        user = data.get("senderStaffId") or data.get("senderId")
        chat = user if scope == ChatScope.PRIVATE else data.get("conversationId")
        if scope is None or not user or not chat:
            return
        user_id, chat_id = str(user), str(chat)
        message_id = str(data.get("msgId") or "")
        if message_id:
            if message_id in self._seen_ids:
                return
            self._seen_ids[message_id] = None
            if len(self._seen_ids) > 500:
                self._seen_ids.popitem(last=False)
        self._cache_webhook((scope, chat_id), data)

        text = (data.get("text") or {}).get("content") or ""
        content = data.get("content") or {}
        msg_type = data.get("msgtype")
        media = []
        if msg_type == "richText":
            fragments = []
            for part in content.get("richText") or data.get("richText") or []:
                if isinstance(part, dict):
                    fragments.append(part.get("text") or "")
                    if part.get("type") == "picture" or part.get("pictureDownloadCode"):
                        media.append((AttachmentKind.IMAGE, part))
                    elif part.get("type") == "file" and part.get("downloadCode"):
                        media.append((AttachmentKind.FILE, part))
                    elif part.get("type") == "video" and part.get("downloadCode"):
                        media.append((AttachmentKind.VIDEO, part))
            text = "".join(fragments) or text
        elif msg_type in _MEDIA_KINDS:
            media.append((_MEDIA_KINDS[msg_type], content))

        robot_code = (
            self._settings.dingtalk_robot_code
            or data.get("robotCode")
            or self._settings.dingtalk_client_id
        )
        attachments = []
        for kind, info in media:
            code = info.get("downloadCode") or info.get("pictureDownloadCode")
            if not isinstance(code, str) or not code:
                continue
            try:
                attachments.append(await self._download(kind, info, code, robot_code))
            except (_DingTalkError, ProxyRequiredError, OSError, ValueError) as exc:
                logger.warning("钉钉附件下载失败（%s）。", type(exc).__name__)
        await self.emit_inbound(
            InboundMessage(
                channel=self.channel_type,
                scope=scope,
                chat_id=chat_id,
                user_id=user_id,
                user_name=data.get("senderNick") or "",
                message_id=message_id,
                text=text.strip(),
                mentioned_bot=scope == ChatScope.PRIVATE
                or bool(data.get("isInAtList"))
                or "@" in text,
                is_voice_input=msg_type == "audio",
                attachments=attachments,
                raw={key: value for key, value in data.items() if key != "sessionWebhook"},
            )
        )

    async def _access_token(self) -> str:
        async with self._token_lock:
            if self._token and monotonic() < self._token_expires_at - 120:
                return self._token
            started = monotonic()
            result = await self._post(
                f"{_API_ROOT}/oauth2/accessToken",
                {
                    "appKey": self._settings.dingtalk_client_id,
                    "appSecret": self._settings.dingtalk_client_secret,
                },
                operation="获取访问令牌",
            )
            token, ttl = result.get("accessToken"), result.get("expireIn")
            if not isinstance(token, str) or not token or not isinstance(ttl, int) or ttl <= 0:
                raise _DingTalkError("钉钉返回的访问令牌或有效期无效。")
            self._token, self._token_expires_at = token, started + ttl
            return token

    async def _download(
        self, kind: AttachmentKind, info: dict[str, Any], code: str, robot_code: str
    ) -> Attachment:
        result = await self._post(
            f"{_API_ROOT}/robot/messageFiles/download",
            {"downloadCode": code, "robotCode": robot_code},
            operation="获取附件下载地址",
            token=await self._access_token(),
        )
        url = result.get("downloadUrl")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise _DingTalkError("钉钉未返回有效的附件下载地址。")
        path = None
        try:
            with _private_http():
                async with self._client_for(url).stream("GET", url) as response:
                    response.raise_for_status()
                    filename = _basename(info.get("fileName") or result.get("fileName") or "")
                    mime_type = response.headers.get("content-type", "").partition(";")[0]
                    if not mime_type or mime_type == "application/octet-stream":
                        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                    suffix = (
                        Path(filename).suffix.lower()
                        or mimetypes.guess_extension(mime_type)
                        or ".bin"
                    )
                    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                        suffix = ".bin"
                    media_dir = self._settings.media_dir
                    media_dir.mkdir(parents=True, exist_ok=True)
                    path = media_dir / f"{uuid4().hex}{suffix}"
                    size = 0
                    with path.open("wb") as output:
                        async for chunk in response.aiter_bytes(64 * 1024):
                            size += output.write(chunk)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, asyncio.CancelledError) as exc:
            if path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise _DingTalkError(f"钉钉附件读取失败（{type(exc).__name__}）。") from None
        return Attachment(
            kind=kind,
            filename=filename if filename not in ("", ".", "..") else f"{kind.value}{suffix}",
            mime_type=mime_type,
            local_path=str(path),
            size_bytes=size,
            source_ref=str(info["fileId"]) if info.get("fileId") else None,
        )

    async def send(self, message: OutboundMessage) -> str | None:
        blocks = [message.text]
        for attachment in message.attachments:
            name = _basename(attachment.filename) or "附件"
            url = attachment.url or ""
            blocks.append(
                f"附件：{name}\n{url}"
                if url.startswith(("https://", "http://"))
                else f"附件：{name}（未上传）"
            )
        text = "\n\n".join(filter(None, blocks))
        try:
            chunks = split_message(text, 3800)
        except ValueError:
            chunks = [text[i : i + 3800] for i in range(0, len(text), 3800)]
        first_id = None
        key = (message.scope, message.chat_id)
        for chunk in filter(str.strip, chunks):
            markdown = {"title": "MuseConnect", "text": chunk}
            hook = self._webhooks.get(key)
            if hook is not None and hook[1] > int(time() * 1000):
                result = await self._post(
                    hook[0], {"msgtype": "markdown", "markdown": markdown}, operation="会话回复"
                )
            else:
                self._webhooks.pop(key, None)
                # Reply IDs carry no URL; expired or absent hooks use OpenAPI too.
                result = await self._send_proactive(message, markdown)
            sent_id = result.get("messageId") or result.get("processQueryKey")
            if first_id is None and sent_id:
                first_id = str(sent_id)
        return first_id

    async def _send_proactive(
        self, message: OutboundMessage, markdown: dict[str, str]
    ) -> dict[str, Any]:
        if message.scope == ChatScope.PRIVATE:
            method, target = "oToMessages/batchSend", {"userIds": [message.chat_id]}
        else:
            method, target = "groupMessages/send", {"openConversationId": message.chat_id}
        return await self._post(
            f"{_API_ROOT}/robot/{method}",
            {
                "robotCode": self._settings.dingtalk_robot_code
                or self._settings.dingtalk_client_id,
                **target,
                "msgKey": "sampleMarkdown",
                "msgParam": json.dumps(markdown, ensure_ascii=False),
            },
            operation="主动推送",
            token=await self._access_token(),
        )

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
