"""Async interface to the muse-cli 0.3.25 gateway and chat protocol."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import secrets
import struct
import time
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any, Literal, TypeVar
from urllib.parse import quote, unquote
from weakref import WeakValueDictionary

from muse_cli import cli as sdk_cli
from muse_cli import gateway as sdk
from muse_cli.bridge import approval_row

from muse_connect.config import Settings
from muse_connect.core.diagnostics import MuseRequestError
from muse_connect.core.formatter import is_http_link, strip_muse_placeholders
from muse_connect.models import (
    ApprovalChoice,
    ApprovalRequest,
    Attachment,
    GatewayStatus,
    MuseActivityInfo,
    MuseChoiceGroup,
    MuseConnectorInfo,
    MuseFileInfo,
    MuseGoalInfo,
    MuseMailInfo,
    MuseMailThreadInfo,
    MuseMessage,
    MuseOverviewInfo,
    MuseReply,
    MuseSearchHit,
    MuseSession,
    MuseTaskInfo,
    PollEventsResult,
    utc_now,
)
from muse_connect.muse.approvals import (
    READ_TIMEOUT,
    ApprovalDecisionError,
    ApprovalReadError,
    UnavailableApprovals,
)
from muse_connect.muse.base import (
    MuseAuthError,
    MuseClient,
    MuseError,
    MuseGatewayError,
    ProgressCallback,
    interjection_origin,
)
from muse_connect.muse.followups import FollowupMessage, ReplyWindows, followup_target
from muse_connect.muse.media import (
    _MAX_UPLOAD_FILE_BYTES,
    _basename,
    _kind,
    _read_file_head,
    attachment_resources,
    build_workspace_upload_path,
    extract_attachments_from_event,
    prepare_outbound_items,
    sniff_image_mime,
    upload_workspace_file,
)
from muse_connect.proxy import ProxyManager, ProxyRequiredError, ProxyValidationError

_LOG = logging.getLogger(__name__)
_COOKIE_NAME = re.compile(r"[!#$%&'*+.\^_`|~0-9a-zA-Z-]+")
_COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*")
_BARE_TOKEN = re.compile(r"[^=;\s]+={0,2}")
_COOKIE_HINT = "请提供包含有效 hatch_sess 的 Muse Cookie。"
_AUTH_EXPIRED = "Muse 登录已失效，请更新 hatch_sess。"
_PROXY_LOCK = Lock()
_PROXY_ENV = tuple(
    key for scheme in ("http", "https", "wss", "all")
    for key in (f"{scheme}_proxy", f"{scheme.upper()}_PROXY")
)
_NO_PROXY_ENV = ("no_proxy", "NO_PROXY")
_POLL_INTERVAL = 0.5
_PAGE_SIZE = 50
_MAX_INTERJECTION_EXTENSION_SEC = 240.0
_NOISE_MAX_CHUNK = 65489
_NOISE_MAX_CHUNKS = 256
_NOISE_MAX_ASSEMBLY = 0x1000000  # 16 MiB
_MAIL_DISABLED_CODES = ("email_not_enabled", "email_upstream_rejected", "emailMailboxNotFound")
_T = TypeVar("_T")


def _send_envelope_chunked(gw: Any, service_id: int, frame_bytes: bytes) -> None:
    """Split large outbound ServiceRequests into NoiseTransportFrame chunks (<= 65489 B)."""
    outer = sdk.ServiceRequest(service=service_id, payload=frame_bytes)
    payload = outer.SerializeToString()
    total = max(1, (len(payload) + _NOISE_MAX_CHUNK - 1) // _NOISE_MAX_CHUNK)
    if total > _NOISE_MAX_CHUNKS or len(payload) > _NOISE_MAX_ASSEMBLY:
        raise MuseGatewayError("附件体积过大，单次请求超出 Muse 网关传输上限。")
    chunk_id = struct.unpack("<q", os.urandom(8))[0]
    with gw._send_lock:
        for index in range(total):
            start = index * _NOISE_MAX_CHUNK
            part = payload[start : start + _NOISE_MAX_CHUNK]
            frame = sdk.NoiseTransportFrame(
                chunk_id=chunk_id,
                chunk_index=index,
                total_chunks=total,
                payload=part,
            )
            gw.ws.send_bytes(bytes(gw.noise.encrypt(frame.SerializeToString())))


def _install_chunked_sender(gw: Any) -> Any:
    """Equip a live muse-cli Gateway with multi-chunk outbound Noise framing."""
    if (
        hasattr(gw, "noise")
        and hasattr(gw, "ws")
        and hasattr(gw, "_send_lock")
        and not getattr(gw, "_muse_connect_chunked_sender", False)
    ):
        gw._send_envelope = lambda service_id, frame_bytes: _send_envelope_chunked(
            gw, service_id, frame_bytes
        )
        gw._muse_connect_chunked_sender = True
    return gw


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    rows = _object(data).get(key)
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int(value: Any) -> int:
    return value if type(value) is int else 0


def parse_cookie_input(raw: str) -> dict[str, str]:
    """Normalize the four accepted formats without echoing credential material."""
    raw = raw.strip().removeprefix("\ufeff").strip()
    if raw.startswith(("{", "[")):
        try:
            data = _object(json.loads(raw))
        except ValueError:
            raise MuseAuthError(_COOKIE_HINT) from None
        candidates = _object(data.get("cookies", data))
    else:
        jar = False
        candidates = {}
        for line in raw.splitlines():
            line = line.strip(" \r\n").removeprefix("#HttpOnly_")
            if line.startswith("#"):
                continue
            columns = line.split("\t")
            if len(columns) >= 7:
                jar = True
                if columns[0].lower() in {"muse.ai", ".muse.ai"}:
                    candidates[columns[5]] = columns[6]
        if not jar:
            explicit_header = raw[:7].lower() == "cookie:"
            if explicit_header:
                raw = raw[7:].strip()
            if (
                not explicit_header
                and not raw.startswith("hatch_sess=")
                and _BARE_TOKEN.fullmatch(raw)
            ):
                candidates = {"hatch_sess": raw}
            else:
                for part in raw.split(";"):
                    if part.strip():
                        key, separator, value = part.partition("=")
                        if not separator:
                            raise MuseAuthError(_COOKIE_HINT)
                        candidates[key.strip()] = value.strip()

    cookies: dict[str, str] = {}
    for name, value in candidates.items():
        if not _COOKIE_NAME.fullmatch(name) or not isinstance(value, str):
            raise MuseAuthError(_COOKIE_HINT)
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        if not _COOKIE_VALUE.fullmatch(value):
            raise MuseAuthError(_COOKIE_HINT)
        cookies[name] = value
    if not cookies.get("hatch_sess"):
        raise MuseAuthError(_COOKIE_HINT)
    return cookies


def _cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookies.items())


@contextmanager
def _proxy_environment(proxy: str | None, *, no_proxy: str = "") -> Iterator[None]:
    # SDK auth and WebSocket constructors both use curl's environment proxy.
    with _PROXY_LOCK:
        previous = {key: os.environ.get(key) for key in (*_PROXY_ENV, *_NO_PROXY_ENV)}
        try:
            for key in _PROXY_ENV:
                if proxy:
                    os.environ[key] = proxy
                else:
                    os.environ.pop(key, None)
            for key in _NO_PROXY_ENV:
                os.environ[key] = "" if proxy else no_proxy
            yield
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _upstream_error(operation: str, exc: Exception, *, opening: bool = False) -> MuseError:
    # SDK exceptions may embed HTTP bodies or URLs with credentials. Expose only
    # the operation and numeric status, including in exception chains and logs.
    status = 0
    if isinstance(exc, sdk.AuthError):
        match = re.match(r"(?:api/session|auth/check|hatch/token) -> (\d{3})", str(exc))
        status = int(match[1]) if match else 0
        if (
            status != 429
            and status < 500
            and not str(exc).startswith("api/session returned non-JSON")
        ):
            return MuseAuthError(_AUTH_EXPIRED)
    elif isinstance(exc, sdk.GatewayError):
        status = _int(exc.status)
        if status == 401 or (opening and status == 403):
            return MuseAuthError(_AUTH_EXPIRED)
    detail = f"（HTTP {status}）" if status > 0 else ""
    result = "超时" if isinstance(exc, TimeoutError) else "失败"
    return MuseRequestError(
        f"Muse {operation}{result}{detail}。", timeout=isinstance(exc, TimeoutError), status=status
    )


def _seq(event: dict[str, Any]) -> int:
    return _int(event.get("seq"))


def _message_id(event: dict[str, Any]) -> str:
    return _text(sdk_cli.fmt_event(event)["message_id"])


def _media_key(
    gw: sdk.Gateway, event: dict[str, Any], session_id: str | None
) -> tuple[str, str | None, int, str]:
    return gw.vm_id, session_id, _seq(event), _message_id(event)


def _time_ms(value: Any) -> datetime | None:
    if _int(value) > 0:
        with suppress(ValueError, OverflowError, OSError):
            return datetime.fromtimestamp(value / 1000, tz=UTC)
    return None


def _role(event: dict[str, Any]) -> Literal["user", "assistant", "system"] | None:
    match event.get("event_name"):
        case "message.user":
            return "user"
        case "message.assistant":
            return "assistant"
        case "message.system":
            return "system"
        case "delta.presentation":
            return "user" if _object(event.get("payload")).get("role") == "user" else "assistant"
        case _:
            return None


_UPLOAD_PLACEHOLDER_RE = re.compile(r"[ \t]*\[(?:image|video|audio|file|document):[^\]\s]+ [^\]]+\]")
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _extract_choices(event: dict[str, Any]) -> list[MuseChoiceGroup]:
    """Extract interactive option widgets attached to a Muse message payload."""
    payload = _object(event.get("payload"))
    widgets = payload.get("widgets")
    if not isinstance(widgets, list):
        return []
    groups: list[MuseChoiceGroup] = []
    for widget in widgets:
        if not isinstance(widget, dict):
            continue
        kind = _text(widget.get("kind") or widget.get("type")).lower()
        if kind != "option":
            continue
        raw_options = _object(widget.get("data")).get("options")
        if not isinstance(raw_options, list):
            continue
        options = [item.strip() for item in raw_options if isinstance(item, str) and item.strip()]
        if not options:
            continue
        selected = _text(_object(_object(widget.get("state")).get("data")).get("selectedText"))
        groups.append(
            MuseChoiceGroup(
                widget_id=_text(widget.get("widget_id") or widget.get("id")),
                options=options,
                selected=selected or None,
            )
        )
    return groups


def _presentation_link(event: dict[str, Any]) -> str:
    payload = _object(event.get("payload"))
    # muse-cli treats presentations without a role as assistant output.
    if (
        payload.get("kind") != "external_link"
        or payload.get("role", "assistant") != "assistant"
        or event.get("role", "assistant") != "assistant"
    ):
        return ""
    url = _text(_object(payload.get("data")).get("url"))
    return url if is_http_link(url) else ""


def _event_text(event: dict[str, Any]) -> str:
    # Never turn widget labels or fallback Markdown into a second reply.
    if event.get("event_name") == "delta.presentation":
        return _presentation_link(event)
    text = _text(sdk_cli.fmt_event(event)["text"])
    if not text:
        return ""
    cleaned = strip_muse_placeholders(text)
    if attachment_resources(event):
        cleaned = _UPLOAD_PLACEHOLDER_RE.sub("", cleaned)
    cleaned = _EXCESS_BLANK_LINES_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def _explicit_commentary(event: dict[str, Any]) -> bool:
    payload = _object(event.get("payload"))
    return payload.get("is_commentary") is True or payload.get("channel") == "commentary"


def _streaming_draft(event: dict[str, Any]) -> bool:
    """True when an assistant message is still streaming and has not set status yet."""
    return (
        event.get("event_name") == "message.assistant"
        and not _explicit_commentary(event)
        and not _object(event.get("payload")).get("status")
    )


def _commentary(event: dict[str, Any]) -> bool:
    return event.get("event_name") == "message.assistant" and (
        _explicit_commentary(event) or not _object(event.get("payload")).get("status")
    )


@dataclass
class _SentPrompt:
    text: str
    has_attachments: bool
    after_seq: int
    echo_seq: int = 0

    def matches(self, event: dict[str, Any], text: str) -> bool:
        return text == self.text or (
            self.has_attachments
            and (
                _UPLOAD_PLACEHOLDER_RE.sub("", text).strip() == self.text
                or (not self.text and bool(attachment_resources(event)))
            )
        )


@dataclass
class _ActiveTurn:
    origin: str | None
    prompts: list[_SentPrompt]
    timeout: float
    deadline: float
    hard_deadline: float
    pending: int = 0
    accepting: bool = True
    # For a quoted response or presentation, remember the sequence of its root prompt.
    own_message_ids: dict[str, int] = field(default_factory=dict)

    def is_open(self, now: float) -> bool:
        return self.accepting and now < self.deadline

    def extend(self, now: float) -> None:
        self.deadline = min(self.hard_deadline, max(self.deadline, now + self.timeout))


def _history_page(
    gw: sdk.Gateway,
    session_id: str | None,
    limit: int,
    *,
    before_seq: int | None = None,
    timeout: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    body: dict[str, Any] = {"limit": limit}
    if session_id is not None:
        body["session_id"] = session_id
    if before_seq is not None:
        body["before_seq"] = before_seq
    data = _object(gw.call_json("chat.history", body=body, timeout=timeout))
    events = data.get("chat_events")
    rows = (
        [event for event in events if isinstance(event, dict)] if isinstance(events, list) else []
    )
    return sorted(rows, key=_seq), data.get("has_more") is True


def _approval_choices(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    choices = {}
    for option in row["options"]:
        choice_id = option["kind"]
        if option.get("scope"):
            choice_id += ":" + quote(option["scope"], safe="")
        if row["revision"] is not None:
            choice_id += f"@{row['revision']}"
        choices[choice_id] = option
    return choices


def _denies(decision: str) -> bool:
    return decision.startswith(("deny", "reject", "block")) or decision == "no"


def _parse_approval(value: Any, now_ms: int) -> tuple[ApprovalRequest, dict[str, Any]] | None:
    raw = _object(value)
    try:
        row = approval_row(raw, now_ms)
    except TypeError:
        return None  # malformed sentinel display payload
    if row is None:
        return None
    choices = _approval_choices(row)
    details = [f"{detail['label']}：{detail['value']}" for detail in row["details"]]
    description = "\n".join(
        part for part in (row["summary"] or _text(raw.get("description")), *details) if part
    )
    approval = ApprovalRequest(
        approval_id=row["id"],
        title=_text(raw.get("title")) or row["title"],
        description=description,
        category=_text(raw.get("category")) or _text(raw.get("kind")) or "action",
        session_id=row["session_id"],
        created_at=_time_ms(raw.get("requested_at_ms")) or utc_now(),
        raw=raw,
        choices=[
            ApprovalChoice(
                id=choice_id,
                label=option["label"],
                style="danger"
                if _denies(option["kind"])
                else "primary"
                if option["kind"].startswith("allow")
                else "default",
            )
            for choice_id, option in choices.items()
        ],
    )
    return approval, row


class MuseGateway(MuseClient):
    def __init__(
        self,
        settings: Settings,
        *,
        proxy_manager: ProxyManager | None = None,
        profile_cookie: str | None = None,
        expected_vm: str = "",
    ) -> None:
        self.settings = settings
        self._profile_cookie = profile_cookie
        self.login_expired = False
        self._expected_vm = expected_vm
        self._proxy_manager = proxy_manager or ProxyManager(settings)
        self._lock = asyncio.Lock()
        self._send_locks: WeakValueDictionary[str | None, asyncio.Lock] = WeakValueDictionary()
        self._turns: dict[str | None, _ActiveTurn] = {}
        self._followups = ReplyWindows()
        self._gateway: sdk.Gateway | None = None
        self._gateway_proxy: str | None = None
        self._quota_login: tuple[str, str] | None = None
        self._status = GatewayStatus(
            cookie_present=bool(
                profile_cookie or settings.muse_cookie.strip() or settings.cookies_file.is_file()
            )
        )
        self._node_id = os.environ.get("MUSE_NODE_ID") or secrets.token_hex(8)
        self._media_cache: OrderedDict[tuple, tuple[list[dict[str, Any]], list[Attachment]]] = (
            OrderedDict()
        )

    async def _serialized(self, work: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
        await self._lock.acquire()

        async def run() -> _T:
            try:
                return await work()
            finally:
                self._lock.release()

        # Cancellation stops the caller, not the blocking SDK operation. The
        # operation keeps the lock until it really has finished with the socket.
        task = asyncio.create_task(run())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise

    async def _work(self, fn: Callable[[], _T]) -> _T:
        return await self._serialized(lambda: asyncio.to_thread(fn))

    def _close_sync(self) -> None:
        gw, self._gateway = self._gateway, None
        self._gateway_proxy = None
        self._quota_login = None
        if gw is not None:
            gw.close()
        self._status = self._status.model_copy(update={"connected": False, "authenticated": False})

    def _resolve_proxy(self) -> str | None:
        try:
            return self._proxy_manager.resolve("muse", target_url="https://muse.ai/")
        except (ProxyRequiredError, ProxyValidationError) as exc:
            raise MuseGatewayError(str(exc)) from exc

    def quota_login(self) -> tuple[str, str] | None:
        # Keep the VM and its credential together. A CLI login can replace the
        # service cookie file while the old socket is still serving requests.
        return self._quota_login

    def _auth_candidate(self, path: Path, *, proxy: str | None) -> tuple[sdk.Gateway, str, str]:
        try:
            cookies = _cookie_header(
                parse_cookie_input("Cookie: " + sdk.load_cookies(os.fspath(path)))
            )
        except MuseError:
            raise
        except Exception as exc:
            raise _upstream_error("连接", exc, opening=True) from None
        return self._open_cookie(cookies, proxy=proxy, vm_id=os.environ.get("MUSE_VM_ID") or None)

    def _open_cookie(
        self, cookies: str, *, proxy: str | None, vm_id: str | None = None
    ) -> tuple[sdk.Gateway, str, str]:
        try:
            with _proxy_environment(proxy):
                gw = _install_chunked_sender(sdk.Gateway(cookies, vm_id=vm_id))
        except Exception as exc:
            raise _upstream_error("连接", exc, opening=True) from None
        if self._expected_vm and self._expected_vm != gw.vm_id:
            gw.close()
            raise MuseAuthError("登录身份与已保存的 Muse 账号不符。")

        try:
            identity = self._identity(gw)
        except Exception as exc:
            error = _upstream_error("读取身份", exc)
            if isinstance(error, MuseAuthError):
                gw.close()
                raise error from None
            # The handshake has already authenticated; identity is display data.
            identity = ""
        return gw, identity, cookies

    @staticmethod
    def _identity(gw: sdk.Gateway) -> str:
        value = gw.call_json("identity", timeout=5)
        data = _object(value)
        return (
            _text(value)
            or _text(data.get("email"))
            or _text(data.get("name"))
            or _text(data.get("muse_id"))
        )

    def _stage_cookie(
        self,
        cookies: dict[str, str],
        *,
        proxy: str | None,
        validate_vm: Callable[[str], None] | None = None,
    ) -> tuple[sdk.Gateway, str, str]:
        dest = self.settings.cookies_file
        candidate: Path | None = None
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=dest.parent, prefix=".cookies-", delete=False
            ) as file:
                candidate = Path(file.name)
                if os.name == "posix":
                    os.fchmod(file.fileno(), 0o600)
                file.write(_cookie_header(cookies) + "\n")
            gw, identity, header = self._auth_candidate(candidate, proxy=proxy)
            try:
                if validate_vm is not None:
                    validate_vm(gw.vm_id)
                os.replace(candidate, dest)
            except BaseException:
                gw.close()
                raise
            candidate = None
            return gw, identity, header
        except OSError:
            raise MuseGatewayError("Muse Cookie 保存失败，请检查数据目录权限。") from None
        finally:
            if candidate is not None:
                with suppress(OSError):
                    candidate.unlink(missing_ok=True)

    def _activate(
        self, gw: sdk.Gateway, identity: str, header: str, *, proxy: str | None
    ) -> GatewayStatus:
        if self._status.vm_id != gw.vm_id:
            self._followups = ReplyWindows()
        self._close_sync()
        self._gateway = gw
        self.login_expired = False
        self._gateway_proxy = proxy
        self._quota_login = (gw.vm_id, header)
        self._status = GatewayStatus(
            connected=True,
            authenticated=True,
            cookie_present=True,
            vm_id=gw.vm_id,
            identity=identity,
            last_checked_at=utc_now(),
        )
        return self._status.model_copy()

    def _ensure_gateway(self) -> sdk.Gateway:
        path = self.settings.cookies_file
        try:
            proxy = self._resolve_proxy()
            if self._gateway is not None and proxy == self._gateway_proxy:
                return self._gateway
            # A request can arrive after the policy changes but before the listener runs.
            self._close_sync()
            if self._profile_cookie:
                # The encrypted login belongs to this profile, never to the service VM.
                gw, identity, header = self._open_cookie(self._profile_cookie, proxy=proxy)
                self._expected_vm = gw.vm_id
            elif path.is_file():
                gw, identity, header = self._auth_candidate(path, proxy=proxy)
            elif self.settings.muse_cookie.strip():
                gw, identity, header = self._stage_cookie(
                    parse_cookie_input(self.settings.muse_cookie), proxy=proxy
                )
            else:
                raise MuseAuthError("请先配置 Muse Cookie（hatch_sess）。")
        except MuseError as exc:
            self._close_sync()
            self._status = GatewayStatus(
                cookie_present=bool(
                    self._profile_cookie or path.is_file() or self.settings.muse_cookie.strip()
                ),
                last_error=str(exc),
                last_checked_at=utc_now(),
            )
            if isinstance(exc, MuseAuthError):
                self.login_expired = self._status.cookie_present
            raise
        self._activate(gw, identity, header, proxy=proxy)
        return gw

    def _rpc_failed(self, operation: str, exc: Exception) -> MuseError:
        error = _upstream_error(operation, exc)
        if isinstance(error, MuseAuthError):
            self.login_expired = True
        if isinstance(error, MuseAuthError) or not isinstance(
            exc, (sdk.GatewayError, TimeoutError)
        ):
            self._close_sync()  # The next read reconnects; don't replay a possibly delivered write.
        self._status = self._status.model_copy(
            update={"last_error": str(error), "last_checked_at": utc_now()}
        )
        return error

    def _on_gateway(self, operation: str, fn: Callable[[sdk.Gateway], _T]) -> _T:
        gw = self._ensure_gateway()
        try:
            return fn(gw)
        except MuseError:
            raise
        except Exception as exc:
            raise self._rpc_failed(operation, exc) from None

    async def _rpc(self, operation: str, fn: Callable[[sdk.Gateway], _T]) -> _T:
        return await self._work(lambda: self._on_gateway(operation, fn))

    async def connect(self) -> GatewayStatus:
        with suppress(MuseError):
            await self._work(self._ensure_gateway)
        return self._status.model_copy()

    async def verify_profile(self) -> GatewayStatus:
        def check() -> GatewayStatus:
            self._ensure_gateway()
            return self._status.model_copy()

        return await self._work(check)

    async def close(self) -> None:
        await self._work(self._close_sync)

    async def reload_proxy(self, _config: Any = None) -> None:
        def reconnect() -> None:
            if (
                self._gateway is not None
                or self.settings.cookies_file.is_file()
                or self.settings.muse_cookie.strip()
            ):
                self._close_sync()
                with suppress(MuseError):
                    self._ensure_gateway()

        await self._work(reconnect)

    async def get_status(self, refresh: bool = False) -> GatewayStatus:
        if not refresh:
            return self._status.model_copy()

        def check() -> GatewayStatus:
            with suppress(MuseError):
                if self._gateway is None:
                    self._ensure_gateway()
                else:
                    identity = self._on_gateway("读取身份", self._identity)
                    self._status = self._status.model_copy(
                        update={
                            "identity": identity,
                            "last_error": None,
                            "last_checked_at": utc_now(),
                        }
                    )
            return self._status.model_copy()

        return await self._work(check)

    async def update_cookie(
        self, raw_cookie: str, *, validate_vm: Callable[[str], None] | None = None
    ) -> GatewayStatus:
        cookies = parse_cookie_input(raw_cookie)

        def update() -> GatewayStatus:
            proxy = self._resolve_proxy()
            gw, identity, header = self._stage_cookie(cookies, proxy=proxy, validate_vm=validate_vm)
            self._media_cache.clear()
            return self._activate(gw, identity, header, proxy=proxy)

        return await self._work(update)

    async def list_sessions(self) -> list[MuseSession]:
        return [session for session in await self.list_console_sessions() if not session.archived]

    async def list_console_sessions(self) -> list[MuseSession]:
        data = _object(await self._rpc("读取对话", lambda gw: gw.call_json("sessions.list")))
        sessions = data.get("sessions")
        mains: list[MuseSession] = []
        side: list[MuseSession] = []
        for row in sessions if isinstance(sessions, list) else []:
            if not isinstance(row, dict):
                continue
            sid = _text(row.get("session_id"))
            main = (
                bool(row["is_primary"])
                if "is_primary" in row
                else not row.get("is_thread", bool(sid))
            )
            if (not main and not sid) or (main and row.get("archived")):
                continue
            session = MuseSession(
                session_id=None if main else sid,
                is_main=main,
                title=_text(row.get("title")) or ("Main Chat" if main else "未命名对话"),
                updated_at_ms=_int(row.get("updated_at_ms")),
                pinned=bool(row.get("pinned")),
                archived=bool(row.get("archived")),
            )
            (mains if main else side).append(session)
        main = (
            max(mains, key=lambda row: row.updated_at_ms)
            if mains
            else MuseSession(is_main=True, pinned=True)
        )
        return [main, *sorted(side, key=lambda row: (not row.pinned, -row.updated_at_ms))]

    async def update_session(self, session_id: str, action: str, title: str = "") -> None:
        if not session_id or action not in {"rename", "pin", "unpin", "archive", "unarchive"}:
            raise MuseGatewayError("无效的对话操作。")
        result = await self._rpc(
            "更新侧边对话",
            lambda gw: sdk_cli.session_op(gw, action, session_id, title),
        )
        if _object(result).get("ok") is False:
            raise MuseGatewayError("Muse 拒绝了对话操作。")

    async def create_session(self, title: str = "") -> MuseSession:
        title = title.strip()

        def start(gw: sdk.Gateway) -> MuseSession:
            data = _object(
                gw.call_json(
                    "session.start",
                    body={
                        "method": "/api/session/start",
                        "params": {"origin": "fresh", "lifecycle": "persistent"},
                    },
                )
            )
            sid = _text(data.get("session_id")) or _text(data.get("id"))
            if not sid:
                raise MuseGatewayError("Muse 创建对话后未返回会话 ID。")
            saved_title = _text(data.get("title"))
            if title:
                try:
                    gw.call_json("session.rename", body={"session_id": sid, "title": title})
                    saved_title = title
                except (sdk.GatewayError, TimeoutError) as exc:
                    # Like cli.start_session, keep the already-created chat accessible.
                    self._rpc_failed("命名对话", exc)
                    _LOG.warning("Muse session created, but renaming failed")
            return MuseSession(
                session_id=sid,
                title=saved_title or "新对话",
                updated_at_ms=_int(data.get("updated_at_ms")),
                pinned=bool(data.get("pinned")),
            )

        return await self._rpc("创建对话", start)

    async def _attachments(self, event: dict[str, Any], session_id: str | None) -> list[Attachment]:
        resources = attachment_resources(event)
        if not resources:
            return []

        async def load() -> list[Attachment]:
            gw = await asyncio.to_thread(self._ensure_gateway)
            key = _media_key(gw, event, session_id)
            cached = self._media_cache.get(key)
            if cached is not None and cached[0] == resources:
                self._media_cache.move_to_end(key)
                return [attachment.model_copy() for attachment in cached[1]]
            def download(ref: str) -> bytes:
                current = self._ensure_gateway()
                with _proxy_environment(self._gateway_proxy):
                    return current.download_file(ref)

            try:
                result = await extract_attachments_from_event(
                    gw, event, self.settings.media_dir, download=download
                )
            except (sdk.GatewayError, sdk.AuthError) as exc:
                raise self._rpc_failed("下载附件", exc) from None
            if len(result) == len(resources):
                self._media_cache[key] = (
                    resources,
                    [attachment.model_copy() for attachment in result],
                )
                self._media_cache.move_to_end(key)
                if len(self._media_cache) > 128:
                    self._media_cache.popitem(last=False)
            return result

        return await self._serialized(load)

    async def _message(
        self, event: dict[str, Any], session_id: str | None, *, origin: str | None = None
    ) -> MuseMessage | None:
        role = _role(event)
        if role is None:
            return None
        payload = _object(event.get("payload"))
        text = _event_text(event)
        attachments = await self._attachments(event, session_id)
        choices = _extract_choices(event)
        if (
            not text
            and not attachments
            and not choices
            and not (origin and attachment_resources(event))
        ):
            return None
        message_type = FollowupMessage if origin else MuseMessage
        return message_type(
            **({"origin": origin} if origin else {}),
            seq=_seq(event),
            message_id=_message_id(event),
            session_id=session_id,
            role=role,
            text=text,
            attachments=attachments,
            choices=choices,
            is_commentary=_commentary(event),
            created_at=_time_ms(
                event.get("occurred_at_ms")
                or event.get("display_text_updated_at_ms")
                or payload.get("display_text_updated_at_ms")
            )
            or utc_now(),
            raw=event,
        )

    async def get_history(
        self, session_id: str | None = None, limit: int = 20
    ) -> list[MuseMessage]:
        return await self.get_history_before(session_id, limit, before_seq=None)

    async def get_history_before(
        self, session_id: str | None, limit: int, *, before_seq: int | None
    ) -> list[MuseMessage]:
        session_id = session_id or None
        messages: list[MuseMessage] = []
        before = before_seq
        while len(messages) < limit:
            events, more = await self._rpc(
                "读取历史",
                lambda gw, page=before: _history_page(gw, session_id, limit, before_seq=page),
            )
            for event in reversed(events):
                if before is not None and _seq(event) >= before:
                    continue
                message = await self._message(event, session_id)
                if message is not None:
                    messages.append(message)
                    if len(messages) == limit:
                        break
            oldest = _seq(events[0]) if events else 0
            if not more or oldest <= 0 or (before is not None and oldest >= before):
                break
            before = oldest
        return list(reversed(messages))

    async def send_message(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MuseReply:
        session_id = session_id or None
        lock = self._send_locks.get(session_id)
        if lock is None:
            lock = self._send_locks[session_id] = asyncio.Lock()
        async with lock:
            items = await prepare_outbound_items(self, text, attachments)
            prompt = await self._send_prompt(session_id, items)
            assert prompt is not None  # A normal send has no turn to expire.
            timeout = self.settings.muse_reply_timeout_sec
            deadline = asyncio.get_running_loop().time() + timeout
            turn = _ActiveTurn(
                interjection_origin.get(),
                [prompt],
                timeout,
                deadline,
                deadline + min(timeout, _MAX_INTERJECTION_EXTENSION_SEC),
            )
            self._turns[session_id] = turn
            try:
                return await self._wait_for_reply(session_id, turn, on_progress)
            finally:
                turn.accepting = False
                del self._turns[session_id]

    async def _send_prompt(
        self,
        session_id: str | None,
        items: list[dict[str, Any]],
        turn: _ActiveTurn | None = None,
    ) -> _SentPrompt | None:
        loop = asyncio.get_running_loop()

        def send(gw: sdk.Gateway) -> int | None:
            # Snapshot immediately before writing so identical follow-ups can't match old echoes.
            timeout = None
            if turn is not None:
                now = loop.time()
                if not turn.is_open(now):
                    return None
                timeout = min(turn.deadline - now, 10.0)
            events, _ = _history_page(gw, session_id, 1, timeout=timeout)
            if turn is not None and not turn.is_open(loop.time()):
                return None
            body = {"items": items, "node_id": self._node_id, "capabilities": {}}
            if session_id is not None:
                body["session_id"] = session_id
            gw._open("chat.stream", body=body)
            return max(map(_seq, events), default=0)

        async def dispatch() -> _SentPrompt | None:
            if turn is not None and not turn.is_open(loop.time()):
                return None
            baseline = await asyncio.to_thread(self._on_gateway, "发送消息", send)
            if baseline is None:
                return None
            text = next((_text(item.get("text")) for item in items if item.get("type") == "text"), "")
            prompt = _SentPrompt(
                _EXCESS_BLANK_LINES_RE.sub("\n\n", strip_muse_placeholders(text)).strip(),
                any(item.get("type") != "text" for item in items),
                baseline,
            )
            if turn is not None:
                if not turn.accepting:
                    # The write went out. Retrying as a new turn could send it twice.
                    raise MuseGatewayError("Muse 插话等待超时，请查看会话。")
                turn.prompts.append(prompt)
                turn.extend(loop.time())
            return prompt

        # Publish the prompt before another history read can acquire the SDK transport.
        return await self._serialized(dispatch)

    async def interject(
        self,
        text: str,
        *,
        session_id: str | None = None,
        attachments: list[Attachment] | None = None,
    ) -> bool:
        session_id = session_id or None
        loop = asyncio.get_running_loop()
        turn = self._turns.get(session_id)
        now = loop.time()
        if (
            turn is None
            or turn.origin != interjection_origin.get()
            or not turn.is_open(now)
        ):
            return False

        # Reserve before the first await, including media preparation, so a quiet turn
        # doesn't close while the follow-up is waiting for the (serial) SDK transport.
        turn.pending += 1
        turn.extend(now)

        async def submit() -> bool:
            try:
                items = await prepare_outbound_items(self, text, attachments)
                return await self._send_prompt(session_id, items, turn) is not None
            finally:
                turn.pending -= 1

        # A cancelled follow-up request must still register a write that reaches Muse.
        task = asyncio.create_task(submit())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            raise

    async def _wait_for_reply(
        self,
        session_id: str | None,
        turn: _ActiveTurn,
        on_progress: ProgressCallback | None,
    ) -> MuseReply:
        loop = asyncio.get_running_loop()
        baseline = turn.prompts[0].after_seq
        seen_through = baseline
        last_text = last_activity = loop.time()
        progress: list[str] = []
        found: dict[int, dict[str, Any]] = {}
        latest_assistant_seq: dict[str, int] = {}
        user_seqs: set[int] = set()
        settled = False
        own_message_ids = turn.own_message_ids

        def read(gw: sdk.Gateway, before: int | None) -> tuple[list[dict[str, Any]], bool]:
            remaining = turn.deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            return _history_page(
                gw, session_id, _PAGE_SIZE, before_seq=before, timeout=min(remaining, 10.0)
            )

        async def read_recent(after: int) -> list[dict[str, Any]]:
            # A burst of events between polls can push an echo off the latest page.
            pages = []
            before = None
            while True:
                page, more = await self._rpc("读取回复", lambda gw, bound=before: read(gw, bound))
                pages.append(page)
                oldest = _seq(page[0]) if page else 0
                if not more or oldest <= after or (before is not None and oldest >= before):
                    return [event for page in reversed(pages) for event in page]
                before = oldest

        def in_latest_reply(event: dict[str, Any], after_seq: int) -> bool:
            if not after_seq:
                return True
            seq = _seq(event)
            if seq <= after_seq:
                return False
            target, _ = sdk_cli.reply_relation(event, _object(event.get("payload")))
            mid = _message_id(event)
            return own_message_ids.get(_text(target) or mid, seq) >= after_seq

        while loop.time() < turn.deadline:
            try:
                async with asyncio.timeout_at(turn.deadline):
                    events = await read_recent(seen_through)
            except TimeoutError:
                continue  # An interjection can extend the deadline during this read.
            except MuseGatewayError as exc:
                if isinstance(exc.__cause__, ProxyRequiredError):
                    raise
                await asyncio.sleep(min(_POLL_INTERVAL, max(0.0, turn.deadline - loop.time())))
                continue

            if events:
                seen_through = max(seen_through, _seq(events[-1]))
            for event in events:
                seq = _seq(event)
                if seq <= baseline or found.get(seq) == event:
                    continue
                payload = _object(event.get("payload"))
                role, text = _role(event), _event_text(event)
                mid = _message_id(event)
                if event.get("event_name") == "message.user":
                    user_seqs.add(seq)
                if role == "user" and mid and mid not in own_message_ids:
                    for prompt in turn.prompts:
                        if (
                            not prompt.echo_seq
                            and seq > prompt.after_seq
                            and prompt.matches(event, text)
                        ):
                            prompt.echo_seq = own_message_ids[mid] = seq
                            break
                if role != "assistant":
                    continue
                target, push = sdk_cli.reply_relation(event, payload)
                if push or (target and _text(target) not in own_message_ids):
                    continue
                bubble = event.get("event_name") == "message.assistant"
                has_content = text or attachment_resources(event) or _extract_choices(event)
                # A link can quote an otherwise empty [[hatch_widget:...]] parent.
                if mid and (bubble or has_content):
                    own_message_ids[mid] = own_message_ids.get(
                        _text(target), own_message_ids.get(mid, seq)
                    )
                if not has_content:
                    continue
                previous = found.get(seq)
                found[seq] = event
                if mid and bubble:
                    latest_assistant_seq[mid] = max(seq, latest_assistant_seq.get(mid, 0))
                last_activity = loop.time()
                if bubble or text:
                    last_text = last_activity
                text_changed = bool(text) and (previous is None or _event_text(previous) != text)
                if bubble and text_changed:
                    if _explicit_commentary(event) or _streaming_draft(event):
                        progress.append(text)
                    if on_progress is not None:
                        try:
                            async with asyncio.timeout_at(turn.deadline):
                                await on_progress(text)
                        except TimeoutError:
                            break

            now = loop.time()
            # chat.stream only submits a write. We rely on ordered history echoes and
            # a new completion after the follow-up, not on stream IDs or old drafts.
            echoes = [prompt.echo_seq for prompt in turn.prompts[1:]]
            after_interjection = max(echoes, default=0)
            has_final = all(echoes) and any(
                not _commentary(event) and in_latest_reply(event, after_interjection)
                for event in found.values()
            )
            has_open_draft = any(
                _streaming_draft(event)
                and in_latest_reply(event, after_interjection)
                and latest_assistant_seq.get(_message_id(event), seq) == seq
                for seq, event in found.items()
            )
            has_media_event = any(
                (event.get("event_name") == "delta.presentation" and not _presentation_link(event))
                or bool(attachment_resources(event))
                for event in found.values()
            )
            media_ready = (
                not has_media_event or now - last_activity >= self.settings.muse_media_quiet_sec
            )
            if (
                not turn.pending
                and has_final
                and not has_open_draft
                and now - last_text >= self.settings.muse_reply_quiet_sec
                and media_ready
            ):
                settled = True
                break
            await asyncio.sleep(min(_POLL_INTERVAL, max(0.0, turn.deadline - now)))

        # Stop accepting synchronously, before materializing any attachments.
        turn.accepting = False
        messages, commentary_messages = [], []
        for seq, event in sorted(found.items()):
            if _commentary(event):
                mid = _message_id(event)
                if not _explicit_commentary(event) or latest_assistant_seq.get(mid, seq) != seq:
                    continue
                if (message := await self._message(event, session_id)) is not None:
                    commentary_messages.append(message)
            elif (message := await self._message(event, session_id)) is not None:
                messages.append(message)
        if settled and not messages:
            raise MuseGatewayError("Muse 返回了附件，但下载失败。")
        unique_files = {
            sdk.media_path(file.source_ref): file for msg in messages for file in msg.attachments
        }
        if recipient := followup_target.get():
            last_prompt = max(prompt.echo_seq for prompt in turn.prompts)
            self._followups.remember(
                session_id,
                recipient,
                baseline=baseline,
                timeout=turn.timeout,
                ids=set(own_message_ids),
                last_prompt=last_prompt,
                next_prompt=min((seq for seq in user_seqs if seq > last_prompt), default=None),
            )
        return MuseReply(
            session_id=session_id,
            text="\n\n".join(msg.text for msg in messages if msg.text),
            messages=messages,
            attachments=list(unique_files.values()),
            choices=[choice for msg in messages for choice in msg.choices],
            commentaries=progress,
            commentary_messages=commentary_messages,
            # The router uses this as a dedup key. Neither the previous turn's
            # baseline nor a draft that may complete later belongs to this reply.
            last_seq=max((msg.seq for msg in messages), default=0),
            timed_out=not settled,
        )

    def followup_cursors(self) -> dict[str | None, int]:
        return self._followups.cursors()

    async def poll_main_events(self, after_seq: int) -> list[MuseMessage]:
        # Legacy readers expect completed pushes even when an earlier draft exists.
        result = await self._poll_session_events(
            None, after_seq, include_quoted=False, stop_at_draft=False
        )
        return result.messages

    async def poll_session_events(
        self,
        session_id: str | None,
        after_seq: int,
        *,
        include_quoted: bool = True,
    ) -> PollEventsResult:
        return await self._poll_session_events(
            session_id, after_seq, include_quoted=include_quoted, stop_at_draft=True
        )

    async def _poll_session_events(
        self,
        session_id: str | None,
        after_seq: int,
        *,
        include_quoted: bool,
        stop_at_draft: bool,
    ) -> PollEventsResult:
        before = None
        pending: dict[int, dict[str, Any]] = {}
        while True:
            events, more = await self._rpc(
                "读取主动消息",
                lambda gw, page=before: _history_page(gw, session_id, _PAGE_SIZE, before_seq=page),
            )
            pending.update((_seq(event), event) for event in events if _seq(event) > after_seq)
            if not events or not more:
                break
            oldest = _seq(events[0])
            if oldest <= after_seq or (before is not None and oldest >= before):
                break
            before = oldest

        messages = []
        safe_cursor = after_seq
        has_in_flight = False
        tracking = stop_at_draft and self._followups.active(session_id, after_seq=after_seq)
        # Some streams finish a draft at a later sequence using the same message ID.
        # A superseded draft must not block the cursor forever.
        ordered = sorted(pending.items())
        completed = {
            mid: seq
            for seq, event in ordered
            if event.get("event_name") == "message.assistant"
            and not _commentary(event)
            and (mid := _message_id(event))
        }
        for seq, event in ordered:
            eligible = _role(event) == "assistant"
            window = None
            if tracking and event.get("event_name") == "message.user":
                self._followups.user_message(session_id, seq)
            if eligible and (tracking or not include_quoted):
                target, push = sdk_cli.reply_relation(event, _object(event.get("payload")))
                if tracking:
                    window = self._followups.match(
                        session_id, seq, _message_id(event), _text(target), push=push
                    )
                    # Track parent IDs even when only their link cards need a direct route.
                    if window and window.target.links_only and not (
                        event.get("event_name") == "delta.presentation" and _presentation_link(event)
                    ):
                        window = None
                eligible = bool(window) or include_quoted or not target
            if eligible and stop_at_draft and _streaming_draft(event):
                if completed.get(_message_id(event), 0) > seq:
                    safe_cursor = seq
                    continue
                # Keep this sequence and any later events available for the next poll.
                has_in_flight = True
                break
            if eligible and not _commentary(event):
                origin = window.target.origin if window else None
                message = await self._message(event, session_id, origin=origin)
                if message is not None:
                    if window:
                        window.pending.add(seq)
                    if window and len(message.attachments) < len(attachment_resources(event)):
                        # A presentation can arrive before the generated file is downloadable.
                        if not message.attachments and seq not in window.media_retries:
                            window.media_retries.add(seq)
                            has_in_flight = True
                            break
                        message.text = (
                            message.text + "\n附件下载失败，请在 Muse 中查看原文件。"
                        ).strip()
                    messages.append(message)
            safe_cursor = seq
        return PollEventsResult(
            messages=messages, safe_cursor=safe_cursor, has_in_flight=has_in_flight
        )

    async def list_pending_approvals(self) -> list[ApprovalRequest]:
        def fetch(gw: sdk.Gateway) -> dict[str, Any]:
            try:
                return _object(gw.call_json("egress.approvals", body={}, timeout=READ_TIMEOUT))
            except TimeoutError:
                # A slow Sentinel read says nothing about the chat socket or login.
                raise ApprovalReadError(timeout=True) from None
            except sdk.GatewayError as exc:
                status = _int(exc.status)
                # Sentinel approvals is a separate optional service on the Muse VM.
                # Never treat an absent/unauthorized Sentinel endpoint as Cookie expiry
                # while the core chat session is still valid.
                if status in (401, 403):
                    try:
                        gw.call_json("chat.unread_count", timeout=5)
                    except sdk.GatewayError as chat_error:
                        if chat_error.status in (401, 403):
                            raise sdk.GatewayError(401, "authentication expired") from None
                        raise ApprovalReadError(status=_int(chat_error.status)) from None
                    except TimeoutError:
                        raise ApprovalReadError(timeout=True) from None
                raise ApprovalReadError(status=status) from None

        try:
            data = await self._rpc("读取审批", fetch)
        except ApprovalReadError as exc:
            if exc.status_code in (401, 403, 404, 501, 503):
                return UnavailableApprovals(exc.status_code)
            raise
        entries = next(
            (
                data[key]
                for key in ("pending_approvals", "pending", "approvals")
                if isinstance(data.get(key), list)
            ),
            [],
        )
        latest: dict[str, dict[str, Any]] = {}
        for entry in entries:
            raw = _object(entry)
            aid = _text(raw.get("approval_id"))
            if aid and (
                aid not in latest
                or _int(raw.get("requested_at_ms")) >= _int(latest[aid].get("requested_at_ms"))
            ):
                latest[aid] = raw
        now = int(time.time() * 1000)
        parsed = [
            _parse_approval(row, now)
            for row in sorted(latest.values(), key=lambda v: _int(v.get("requested_at_ms")))
        ]
        return [entry[0] for entry in parsed if entry is not None]

    async def decide_approval(self, approval_id: str, decision: str) -> ApprovalRequest:
        approval_id, decision = approval_id.strip(), decision.strip()
        if not approval_id or not decision:
            raise MuseGatewayError("请指定审批及其选项。")

        def decide(gw: sdk.Gateway) -> ApprovalRequest:
            params = {"approval_id": approval_id}
            response = _object(gw.call_json("egress.approval", path_params=params))
            detail = _object(response.get("approval", response))
            parsed = _parse_approval(detail, int(time.time() * 1000))
            if parsed is None or parsed[0].approval_id != approval_id:
                raise MuseGatewayError("该审批已结束或不存在。")
            approval, row = parsed
            option = _approval_choices(row).get(decision)
            if option is None:
                alias = {"approve": "allow_once", "yes": "allow_once", "no": "deny"}.get(
                    decision.lower(), decision
                )
                option = next(
                    (o for o in row["options"] if o["kind"] == alias and not o.get("scope")), None
                )
            if option is None:
                raise MuseGatewayError("审批选项已变化，请刷新后重新选择。")

            kind, scope = option["kind"], option.get("scope")
            body = {"approval_id": approval_id, "decision": kind, "notification_channel": "ui"}
            if row["revision"] is not None:
                body["expected_message_revision"] = row["revision"]
            if scope:
                body["always_scope"] = scope
                if kind == "allow_always":
                    body["allow_always_scope"] = scope
            result = gw.call_json("egress.approval.decide", path_params=params, body=body)
            if not isinstance(result, dict):
                raise ApprovalDecisionError()
            resolved = _object(result.get("approval", result))
            status = resolved.get("status")
            if result.get("ok") is False or resolved.get("ok") is False:
                raise ApprovalDecisionError()
            if status not in ("approved", "denied", "expired", "pending"):
                # call_json unwraps a successful empty 2xx result into {}.
                if status is not None or (result and result.get("ok") is not True):
                    raise ApprovalDecisionError()
                status = "denied" if _denies(kind) else "approved"
            return approval.model_copy(
                update={
                    "status": status,
                    "decided_at": None
                    if status == "pending"
                    else _time_ms(resolved.get("decided_at_ms")) or utc_now(),
                    "raw": detail | resolved,
                }
            )

        def submit(gw: sdk.Gateway) -> ApprovalRequest:
            try:
                return decide(gw)
            except TimeoutError:
                raise ApprovalDecisionError(timeout=True) from None
            except sdk.GatewayError as exc:
                if exc.status == 401:
                    raise
                raise ApprovalDecisionError(status=_int(exc.status)) from None

        return await self._rpc("提交审批", submit)

    async def get_overview_info(self) -> MuseOverviewInfo:
        def fetch(gw: sdk.Gateway) -> MuseOverviewInfo:
            sessions = _rows(gw.call_json("sessions.list"), "sessions")
            unread = gw.call_json("chat.unread_count")
            if isinstance(unread, dict):
                unread = next(
                    (
                        unread[key]
                        for key in ("unread_count", "count", "unread")
                        if type(unread.get(key)) is int
                    ),
                    0,
                )
            identity = self._status.identity
            if not identity:
                identity = self._identity(gw)
                self._status = self._status.model_copy(update={"identity": identity})

            voice = None
            # Voice is optional; a rejected voice request must leave the chat gateway alone.
            with suppress(Exception):
                voice = gw.call_json("voice.active_voice", timeout=5)
            voice = _object(voice).get("active_voice") or _object(voice).get("voice") or voice
            return MuseOverviewInfo(
                vm_id=gw.vm_id,
                identity=identity,
                session_count=len(sessions),
                unread_count=max(0, _int(unread)),
                active_voice=(
                    _text(voice)
                    or _text(_object(voice).get("name"))
                    or _text(_object(voice).get("voice_name"))
                ),
            )

        overview = await self._rpc("读取账号概览", fetch)
        try:
            overview.pending_approvals_count = len(await self.list_pending_approvals())
        except MuseAuthError:
            raise
        except MuseError:
            pass
        return overview

    async def list_tasks(self) -> list[MuseTaskInfo]:
        data = await self._rpc("读取任务", lambda gw: gw.call_json("tasks.list"))
        tasks = []
        for raw in _rows(data, "schedules"):
            row = sdk_cli.task_row(raw)
            if not (task_id := _text(row["id"])):
                continue
            enabled = row["enabled"] is not False
            tasks.append(
                MuseTaskInfo(
                    task_id=task_id,
                    title=_text(row["title"]) or "未命名任务",
                    schedule=_text(row["schedule"]),
                    enabled=enabled,
                    paused=raw.get("paused", row["pausable"] and not enabled) is True,
                    next_run_at=_text(row["next_run"]),
                    last_status=(
                        _text(raw.get("last_status"))
                        or _text(raw.get("last_run_status"))
                        or _text(_object(raw.get("last_run")).get("status"))
                    ),
                )
            )
        return tasks

    async def list_goals(self) -> list[MuseGoalInfo]:
        data = await self._rpc("读取目标", lambda gw: gw.call_json("goals.list"))
        rows = map(sdk_cli.goal_row, _rows(data, "goals"))
        return [
            MuseGoalInfo(
                goal_id=goal_id,
                title=_text(row["title"]) or "未命名目标",
                status=_text(row["status"]),
                summary=_text(row["subtitle"]),
            )
            for row in rows
            if (goal_id := _text(row["id"]))
        ]

    async def get_mail_info(self, limit: int = 10) -> MuseMailInfo:
        unavailable = MuseMailInfo(available=False, note="当前 Muse 账号未开通 Muse Mail。")

        def fetch(gw: sdk.Gateway) -> MuseMailInfo:
            try:
                mailbox = _object(gw.call_json("email.mailbox.get"))
                if mailbox.get("enabled") is False:
                    return unavailable

                threads: list[MuseMailThreadInfo] = []
                cursor = ""
                seen_cursors: set[str] = set()
                while len(threads) < limit:
                    body = {"cursor": cursor} if cursor else {}
                    data = _object(gw.call_json("email.threads.list", body=body))
                    page = _rows(data, "data")
                    for raw in page:
                        row = sdk_cli.email_thread_row(
                            raw | {"last_message": _object(raw.get("last_message"))}
                        )
                        if not (thread_id := _text(row["id"])):
                            continue
                        threads.append(
                            MuseMailThreadInfo(
                                thread_id=thread_id,
                                subject=_text(row["subject"]) or "无主题",
                                sender=_text(row["last_from"]),
                                snippet=_text(row["preview"]),
                                updated_at=_text(row["last_date"]),
                                unread=(
                                    raw.get("unread") is True
                                    or raw.get("is_unread") is True
                                    or _int(raw.get("unread_count")) > 0
                                ),
                            )
                        )
                        if len(threads) == limit:
                            break
                    cursors = _object(_object(data.get("paging")).get("cursors"))
                    cursor = _text(cursors.get("after"))
                    if not page or not cursor or cursor in seen_cursors:
                        break
                    seen_cursors.add(cursor)
            except sdk.GatewayError as exc:
                # The SDK exposes HTTP bodies as strings and API errors as a text wrapper.
                payload = str(exc.payload)
                if exc.status == 404 or any(code in payload for code in _MAIL_DISABLED_CODES):
                    return unavailable
                if exc.status in (403, 501):
                    # Check core chat before classifying a mail-only failure as unavailable.
                    gw.call_json("chat.unread_count", timeout=5)
                    return unavailable
                raise

            return MuseMailInfo(
                address=_text(mailbox.get("address")) or _text(mailbox.get("email_address")),
                threads=threads,
            )

        return await self._rpc("读取邮件", fetch)

    async def list_connectors(self, *, connected_only: bool = True) -> list[MuseConnectorInfo]:
        data = await self._rpc("读取连接器", lambda gw: gw.call_json("connectors.list"))
        connectors = []
        for raw in _rows(data, "connectors"):
            row = sdk_cli.connector_row(raw)
            connector_id = _text(row["id"])
            state = _text(row["state"]) or "disconnected"
            if connector_id and (not connected_only or state == "connected"):
                connectors.append(
                    MuseConnectorInfo(
                        connector_id=connector_id,
                        name=_text(row["name"]) or connector_id,
                        state=state,
                        description=_text(row["description"]),
                    )
                )
        return connectors

    async def list_cloud_activity(self, limit: int = 10) -> list[MuseActivityInfo]:
        data = await self._rpc("读取云端动态", lambda gw: gw.call_json("activity.list"))
        days = [day | {"activities": _rows(day, "activities")} for day in _rows(data, "days")]
        return [
            MuseActivityInfo(
                activity_id=_text(row["message_id"]),
                title=_text(row["title"]) or "未命名动态",
                status=_text(row["status"]),
                detail=_text(row["subtitle"]) or _text(row["task_label"]),
                created_at=(
                    _text(row["timestamp"]) or sdk_cli._when(row["timestamp"]) or _text(row["date"])
                ),
            )
            for row in sdk_cli.activity_rows({"days": days})[:limit]
        ]

    async def search_messages(
        self, query: str, *, session_id: str | None = None, limit: int = 10
    ) -> list[MuseSearchHit]:
        if not (query := query.strip()):
            return []
        params: dict[str, Any] = {"query": query, "limit": limit}
        if session_id:
            params["session_id"] = session_id
        data = await self._rpc("搜索消息", lambda gw: gw.call_json("chat.search", query=params))
        hits = []
        for raw in _rows(data, "hits")[:limit]:
            row = sdk_cli.search_hit_row(raw)
            session = _object(raw.get("session"))
            # sessions.list exposes the primary chat as None, even when search returns its ID.
            thread = session.get("is_thread", row.get("thread"))
            primary = session.get("is_primary", thread is False) is True
            sid = _text(row["session_id"]) or session_id or None
            hits.append(
                MuseSearchHit(
                    session_id=None if primary else sid,
                    session_title=_text(session.get("title")) or _text(raw.get("session_title")),
                    seq=_int(row["seq"]),
                    role=_text(row["role"]),
                    snippet=_text(row["snippet"]) or _text(row["text"]),
                    created_at=_text(row["at"]),
                )
            )
        return hits

    async def list_session_files(
        self, session_id: str | None = None, limit: int = 15
    ) -> list[MuseFileInfo]:
        if limit <= 0:
            return []
        session_id = session_id or None

        def fetch(gw: sdk.Gateway) -> list[MuseFileInfo]:
            # A file may be several events back, even if the caller only wants one row.
            events, _ = _history_page(gw, session_id, max(_PAGE_SIZE, limit))
            files: list[MuseFileInfo] = []
            seen: set[str] = set()
            for event in reversed(events):
                resources = attachment_resources(event)
                if not resources:
                    continue
                cached = self._media_cache.get(_media_key(gw, event, session_id))
                urls = (
                    {file.source_ref: file.url for file in cached[1]}
                    if cached is not None and cached[0] == resources
                    else {}
                )
                for resource in resources:
                    canonical = resource["canonical"]
                    if canonical in seen:
                        continue
                    seen.add(canonical)
                    filename = _basename(resource.get("filename") or unquote(canonical))
                    mime = (
                        resource.get("mime")
                        or mimetypes.guess_type(filename)[0]
                        or "application/octet-stream"
                    )
                    files.append(
                        MuseFileInfo(
                            filename=filename,
                            kind=_kind(mime, resource["kind"]),
                            mime_type=mime,
                            source_ref=resource["path"],
                            seq=_seq(event),
                            url=urls.get(resource["path"]),
                        )
                    )
                    if len(files) == limit:
                        return files
            return files

        return await self._rpc("读取会话文件", fetch)

    async def upload_file(
        self,
        local_path: Path,
        filename: str,
        *,
        mime_type: str = "application/octet-stream",
    ) -> MuseFileInfo:
        if not local_path.is_file():
            raise MuseGatewayError("待上传的文件不存在。")
        size, head = await asyncio.to_thread(_read_file_head, local_path)
        if size > _MAX_UPLOAD_FILE_BYTES:
            raise MuseGatewayError("文件超过 100 MiB 上传上限。")
        safe_name = " ".join(_basename(filename or local_path.name).split()) or local_path.name
        resolved_mime = (
            sniff_image_mime(head)
            or (
                mime_type.partition(";")[0].strip().lower()
                if mime_type and mime_type != "application/octet-stream"
                else ""
            )
            or mimetypes.guess_type(safe_name)[0]
            or "application/octet-stream"
        )
        dest = build_workspace_upload_path(safe_name)
        uploaded_path = await upload_workspace_file(
            self, dest, local_path=local_path, size_bytes=size
        )
        return MuseFileInfo(
            filename=safe_name,
            kind=_kind(resolved_mime, "file"),
            mime_type=resolved_mime,
            source_ref=f"sandbox://{uploaded_path}",
            seq=0,
            url=None,
        )
