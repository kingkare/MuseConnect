"""FastAPI console, activity stream, and IM callbacks."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import UploadFile

from muse_connect import __version__
from muse_connect.acp.context import THREAD_IDLE_AGE, AcpThreadRegistry, SessionMode
from muse_connect.acp.transport import create_muse_thread, delete_muse_thread, send_muse_prompt
from muse_connect.channels.base import ChannelRegistry
from muse_connect.compat import routes as compat_routes
from muse_connect.compat.engine import CompatEngine
from muse_connect.config import Settings
from muse_connect.core.diagnostics import failure_fields
from muse_connect.core.router import MessageRouter
from muse_connect.core.settings_manager import RuntimeSettingsManager
from muse_connect.core.updater import UpdateChecker
from muse_connect.media.tts import TTSClient, TTSConfigError, TTSError
from muse_connect.models import (
    AcpBridgeStatus,
    AcpRemoteThread,
    Attachment,
    AttachmentKind,
    ChannelStatus,
    ChannelType,
    MuseMailInfo,
    MuseMessage,
    MuseOverviewInfo,
    MuseReply,
    utc_now,
)
from muse_connect.muse.approvals import ApprovalReadError
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError
from muse_connect.proxy import (
    ProxyManager,
    ProxyRequiredError,
    ProxyUpdateRequest,
    ProxyValidationError,
)
from muse_connect.store import StateStore
from muse_connect.web.accounts import PRIMARY, AccountManager, account_id
from muse_connect.web.auth import token_matches, verify_admin_request
from muse_connect.web.browser_login import BrowserLogins
from muse_connect.web.diagnostics import MAX_EVENTS, support_report

if TYPE_CHECKING:
    from muse_connect.channels.onebot_v11 import OneBotV11Adapter
    from muse_connect.core.push import PushConfigManager
    from muse_connect.media.stt import STTClient
    from muse_connect.muse.mock import MockMuseGateway
    from muse_connect.muse.watcher import MuseWatcher

_HEARTBEAT_SECONDS = 15.0
_LOG = logging.getLogger(__name__)
_UPLOAD_KINDS = {
    "image": AttachmentKind.IMAGE,
    "audio": AttachmentKind.AUDIO,
    "video": AttachmentKind.VIDEO,
}


@dataclass
class AppContext:
    settings: Settings
    store: StateStore
    muse: MuseClient
    channels: ChannelRegistry
    router: MessageRouter
    watcher: MuseWatcher
    stt: STTClient | None = None
    tts: TTSClient | None = None
    onebot_adapter: OneBotV11Adapter | None = None
    proxy_manager: ProxyManager | None = None
    started_at: datetime = field(default_factory=utc_now)
    acp_threads: dict[str, AcpRemoteThread] = field(default_factory=dict)
    push_manager: PushConfigManager | None = None
    settings_manager: RuntimeSettingsManager | None = None
    update_checker: UpdateChecker | None = None


class _TokenRequest(BaseModel):
    token: str


class _CookieRequest(BaseModel):
    cookie: str
    expected_vm: str | None = None


class _TTSTestRequest(BaseModel):
    text: str = "你好，这是 MuseConnect 语音合成测试。"
    voice: dict[str, Any] | None = None


class _CreateChatRequest(BaseModel):
    title: str


class _ChatActionRequest(BaseModel):
    session_id: str
    action: Literal["rename", "pin", "unpin", "archive", "unarchive"]
    title: str = ""


class _AcpPromptRequest(BaseModel):
    text: str = ""
    mode: SessionMode = "local_coding"
    attachments: list[Attachment] = Field(default_factory=list)


class _AcpCleanupRequest(BaseModel):
    all: bool = False


class _SendRequest(BaseModel):
    text: str = ""
    session_id: str | None = None


class _PushSendRequest(BaseModel):
    text: str = ""
    channels: list[str] | None = None
    route_ids: list[str] | None = None
    include_prefix: bool = False
    target: dict[str, Any] | None = None


class _DecisionRequest(BaseModel):
    decision: str


class _LogSelection(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=MAX_EVENTS)


class _MockRequest(BaseModel):
    kind: Literal["proactive", "approval"]
    title: str = ""
    text: str = ""


def _path_inside(directory: Path, child: str) -> Path:
    try:
        path = (directory / child).resolve()
        if path.is_relative_to(directory):
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    raise HTTPException(404, "文件不存在。")


def _attachment_json(attachment: Attachment, media_dir: Path) -> dict[str, Any]:
    url = attachment.url
    if attachment.local_path:
        try:
            path = Path(attachment.local_path).resolve()
            if path.parent == media_dir:
                url = "/api/media/" + quote(path.name, safe="")
        except (OSError, RuntimeError, ValueError):
            pass
    return {
        "kind": attachment.kind,
        "filename": attachment.filename,
        "mime_type": attachment.mime_type,
        "url": url,
    }


def _message_json(message: MuseMessage, media_dir: Path) -> dict[str, Any]:
    data = message.model_dump(mode="json", exclude={"raw", "attachments"})
    data["attachments"] = [_attachment_json(a, media_dir) for a in message.attachments]
    return data


def _reply_json(reply: MuseReply, media_dir: Path) -> dict[str, Any]:
    data = reply.model_dump(mode="json", exclude={"messages", "attachments"})
    data["messages"] = [_message_json(message, media_dir) for message in reply.messages]
    data["attachments"] = [_attachment_json(a, media_dir) for a in reply.attachments]
    return data


def _acp_gateway_error(exc: MuseError | ProxyRequiredError | ProxyValidationError) -> HTTPException:
    if isinstance(exc, MuseAuthError):
        return HTTPException(503, "Muse Cookie 已失效或未配置，请在控制台更新。")
    error = exc.__cause__ if isinstance(exc, MuseError) else exc
    if isinstance(error, (ProxyRequiredError, ProxyValidationError)):
        return HTTPException(502, str(error))
    return HTTPException(502, "Muse 请求失败，请检查网关连接后重试。")


def _save_uploads(files: list[UploadFile], directory: Path) -> list[Attachment]:
    directory.mkdir(parents=True, exist_ok=True)
    attachments = []
    written = []
    try:
        for file in files:
            filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1] or "attachment"
            suffix = Path(filename).suffix.lower()
            suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) else ""
            guessed_type = mimetypes.guess_type(filename)[0]
            mime_type = file.content_type or guessed_type or "application/octet-stream"
            kind = _UPLOAD_KINDS.get(mime_type.partition("/")[0], AttachmentKind.FILE)
            destination = directory / f"{uuid4().hex}{suffix}"
            with destination.open("xb") as output:
                written.append(destination)
                shutil.copyfileobj(file.file, output)
            attachments.append(
                Attachment(
                    kind=kind,
                    filename=filename,
                    mime_type=mime_type,
                    local_path=str(destination),
                    size_bytes=file.size,
                )
            )
    except OSError:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return attachments


async def _read_send(request: Request, context: AppContext) -> tuple[_SendRequest, list[Attachment]]:
    async def check_session(sid: str | None) -> None:
        # A disconnected tab may have missed an archive. Check before storing files.
        read_all = getattr(context.muse, "list_console_sessions", None)
        if sid and read_all and any(s.session_id == sid and s.archived for s in await read_all()):
            raise HTTPException(409, "该对话已归档，请先恢复对话。")

    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    try:
        if content_type == "application/json":
            body = _SendRequest.model_validate(await request.json())
            if not body.text.strip():
                raise HTTPException(400, "请输入消息或添加附件。")
            await check_session(body.session_id)
            return body, []
        if content_type == "multipart/form-data":
            async with request.form() as form:
                body = _SendRequest.model_validate(
                    {"text": form.get("text", ""), "session_id": form.get("session_id")}
                )
                files = form.getlist("files")
                if any(not isinstance(file, UploadFile) for file in files):
                    raise HTTPException(400, "请选择要上传的文件。")
                if not body.text.strip() and not files:
                    raise HTTPException(400, "请输入消息或添加附件。")
                await check_session(body.session_id)
                directory = context.settings.media_dir
                saved = await run_in_threadpool(_save_uploads, files, directory) if files else []
                return body, saved
    except (ValidationError, ValueError) as exc:
        raise HTTPException(400, "请检查消息内容和会话 ID。") from exc
    raise HTTPException(415, "请使用 application/json 或 multipart/form-data 提交消息。")


async def _read_proxy_update(
    request: Request, *, optional: bool = False
) -> ProxyUpdateRequest | None:
    try:
        body = await request.body()
        data = json.loads(body) if body.strip() else None
        if optional and (data is None or data == {}):
            return None
        return ProxyUpdateRequest.model_validate(data)
    except ValueError:
        # Request validation errors may include the input, including proxy credentials.
        raise HTTPException(400, "请检查代理配置字段。") from None


async def _read_settings_payload(request: Request, *, optional: bool = False) -> dict[str, Any]:
    raw_body = await request.body()
    if optional and not raw_body.strip():
        return {}
    try:
        body = json.loads(raw_body)
    except ValueError:
        raise HTTPException(400, "请提交 JSON 对象。") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "请提交 JSON 对象。")
    return body


async def _activity_stream(store: StateStore) -> AsyncIterator[str]:
    queue = store.subscribe_activities()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HEARTBEAT_SECONDS
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                yield "event: ping\ndata: {}\n\n"
                deadline = loop.time() + _HEARTBEAT_SECONDS
                continue
            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                continue
            yield f"event: activity\ndata: {event.model_dump_json()}\n\n"
    finally:
        store.unsubscribe_activities(queue)


def create_app(
    context: AppContext,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
) -> FastAPI:
    compat = CompatEngine(context.settings, context.store, context.muse, context.router)
    proxy_manager = context.proxy_manager or ProxyManager(context.settings)
    accounts = AccountManager(context, proxy_manager, compat)
    browser_logins = BrowserLogins(accounts)

    @asynccontextmanager
    async def account_lifespan(app: FastAPI):
        async with compat.lifespan(lifespan)(app):
            try:
                yield
            finally:
                await browser_logins.close()
                await accounts.close()

    app = FastAPI(
        title="MuseConnect",
        version=__version__,
        lifespan=account_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.context = context
    app.state.accounts = accounts
    settings = context.settings
    context.proxy_manager = proxy_manager
    push_manager = context.push_manager or context.router.push_manager
    settings_manager = context.settings_manager or RuntimeSettingsManager(settings)
    update_checker = context.update_checker or UpdateChecker(settings, proxy_manager)
    context.settings_manager = settings_manager
    settings_manager.add_change_listener(accounts.settings_changed)
    context.update_checker = update_checker
    static_override = os.environ.get("MUSE_CONNECT_STATIC_DIR")
    static_dir = (
        Path(static_override) if static_override else Path(__file__).with_name("static")
    ).resolve()

    def require_admin(request: Request) -> None:
        verify_admin_request(request, settings)

    def require_stream_admin(request: Request) -> None:
        verify_admin_request(request, settings, allow_query_token=True)

    api = APIRouter(prefix="/api", dependencies=[Depends(require_admin)])
    api.include_router(browser_logins.router())
    app.websocket("/api/browser-login/screen")(browser_logins.screen)

    async def selected(request: Request) -> AsyncIterator[AppContext]:
        async with accounts.use(
            account_id(request), stream=request.url.path == "/api/events"
        ) as active:
            started = monotonic()
            try:
                yield active
            except (MuseAuthError, ApprovalReadError):
                raise
            except (MuseError, ProxyRequiredError) as exc:
                # Record the operation only, never the URL, request body or SDK exception.
                path = request.url.path
                if path.endswith("/decide"):
                    code = "APPROVAL_DECIDE_FAILED"
                elif path == "/api/chat/send":
                    code = "CHAT_SEND_FAILED"
                elif path == "/api/chats/messages":
                    code = "HISTORY_FAILED"
                elif path.startswith("/api/chats"):
                    code = "SESSION_FAILED"
                elif path.startswith("/api/info/"):
                    code = "INFO_FAILED"
                else:
                    code = "MUSE_REQUEST_FAILED"
                await active.store.record_activity(
                    kind="system",
                    level="error",
                    title="控制台请求失败",
                    channel="web",
                    metadata={
                        "code": code,
                        "duration_ms": round((monotonic() - started) * 1000),
                        **failure_fields(exc),
                    },
                )
                raise

    @api.get("/accounts")
    async def list_accounts() -> dict[str, Any]:
        return {"accounts": await accounts.list()}

    @api.get("/account-routing")
    async def get_routing() -> dict:
        return accounts.routing.view()

    @api.put("/account-routing")
    async def set_routing(request: Request) -> dict:
        return await accounts.update_routing(await _read_settings_payload(request))

    @api.post("/accounts")
    async def add_account(request: Request) -> dict[str, Any]:
        # Read the body manually so validation errors never echo credentials.
        key = await accounts.save(await _read_settings_payload(request))
        return {"id": key, "accounts": await accounts.list()}

    @api.post("/accounts/{key}/{action}")
    async def manage_account(key: str, action: str, request: Request) -> dict[str, Any]:
        if action == "verify":
            await accounts.verify(key)
        elif action == "quota":
            await accounts.refresh(key)
        elif action == "yolo":
            enabled = (await _read_settings_payload(request)).get("enabled")
            await accounts.set_web_yolo(key, enabled)
        elif action == "rename":
            await accounts.rename(key, (await _read_settings_payload(request)).get("label"))
        elif action == "login":
            await accounts.save(await _read_settings_payload(request), key)
        elif action == "remove":
            if key == account_id(request):
                raise HTTPException(409, "请先切换到其他账号。")
            await accounts.remove(key)
        else:
            raise HTTPException(404, "账号操作不存在。")
        return {"id": key, "accounts": await accounts.list()}

    # The mock gateway starts with fresh chats each run. Keep its ownership
    # ledger in memory; real bridge IDs must survive a container restart.
    bridge_registry = (
        None if settings.muse_connect_mock else AcpThreadRegistry(settings.data_dir, "web-bridge")
    )
    acp_owned: set[str] = set()
    acp_busy: set[str] = set()

    @app.exception_handler(MuseAuthError)
    async def auth_error(_request: Request, _exc: MuseAuthError) -> JSONResponse:
        return JSONResponse(
            {"detail": "Muse Cookie 已失效或未配置，请更新 hatch_sess。"}, status_code=401
        )

    @app.exception_handler(MuseError)
    async def gateway_error(_request: Request, exc: MuseError) -> JSONResponse:
        detail = (
            str(exc.__cause__)
            if isinstance(exc.__cause__, ProxyRequiredError)
            else "Muse 请求失败，请检查网关连接后重试。"
        )
        return JSONResponse({"detail": detail}, status_code=502)

    @app.exception_handler(ProxyRequiredError)
    async def proxy_required(_request: Request, exc: ProxyRequiredError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.get("/healthz")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "mock_mode": settings.muse_connect_mock,
            "auth_required": bool(settings.admin_token),
        }

    @app.post("/api/auth/verify")
    async def verify(request: Request, body: _TokenRequest) -> dict[str, bool]:
        if settings.admin_token:
            if not token_matches(body.token, settings.admin_token):
                raise HTTPException(401, "Invalid admin token")
        else:
            verify_admin_request(request, settings)
        return {"ok": True, "auth_required": bool(settings.admin_token)}

    def channel_statuses() -> list[ChannelStatus]:
        registered = {status.channel: status for status in context.channels.statuses()}
        legacy = []
        # Older consoles expect QQ and Telegram rows even when disabled.
        for channel, enabled in (
            (ChannelType.QQ, settings.onebot_enabled),
            (ChannelType.TELEGRAM, settings.telegram_enabled),
        ):
            status = registered.pop(channel, None)
            if status is None:
                status = ChannelStatus(
                    channel=channel,
                    enabled=enabled,
                    detail="Adapter unavailable" if enabled else "Disabled",
                )
            legacy.append(status)
        return [*legacy, *registered.values()]

    def media_status() -> dict[str, Any]:
        tts = context.tts
        return {
            "stt_configured": context.stt is not None and context.stt.is_configured(),
            "stt_model": settings.stt_model,
            "tts_provider": settings.tts_provider,
            "tts_configured": tts is not None and tts.is_configured(),
            "tts_model": tts.effective_model() if tts is not None else settings.tts_model,
            "tts_voice": settings.tts_voice,
            "tts_default_mode": settings.tts_default_mode,
            "ffmpeg_available": shutil.which("ffmpeg") is not None,
        }

    @api.get("/status")
    async def status(context: AppContext = Depends(selected)) -> dict[str, Any]:
        gateway = await context.muse.get_status()
        pending: int | None = 0
        monitor = getattr(context.watcher, "approvals", None)
        if gateway.authenticated:
            if monitor is not None:
                pending = monitor.count
            else:
                try:
                    pending = len(await context.muse.list_pending_approvals())
                except MuseError:
                    pending = None
        return {
            "version": __version__,
            "mock_mode": settings.muse_connect_mock,
            "gateway": gateway,
            "channels": channel_statuses(),
            "media": media_status(),
            "push_targets": push_manager.config.channels,
            "proxy_configured": proxy_manager.is_configured,
            "proxy": proxy_manager.summary().model_dump(mode="json"),
            "pending_approvals_count": pending,
            **(
                {"yolo_mode": monitor.yolo(), "approval_read_failures": monitor.failures}
                if monitor is not None
                else {}
            ),
            "active_bindings_count": len(await context.store.list_bindings()),
        }

    @api.get("/settings")
    async def get_settings() -> dict[str, Any]:
        return settings_manager.to_view()

    async def settings_saved(
        view: dict[str, Any], changed: list[str], *, title: str
    ) -> dict[str, Any]:
        await context.store.record_activity(
            kind="system",
            title=title,
            channel="web",
            metadata={"yolo_mode": settings.muse_yolo_mode} if "muse" in changed else {},
        )
        return {
            "ok": True,
            "reloaded_sections": changed,
            "settings": view,
            "channel_statuses": [
                item.model_dump(mode="json") for item in context.channels.statuses()
            ],
        }

    @api.put("/settings")
    async def update_settings(request: Request) -> dict[str, Any]:
        body = await _read_settings_payload(request)
        try:
            view, changed = await settings_manager.update(context.store, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return await settings_saved(view, changed, title="已更新系统设置")

    @api.post("/settings/reset")
    async def reset_settings(request: Request) -> dict[str, Any]:
        body = await _read_settings_payload(request, optional=True)
        section = body.get("section")
        if body.keys() - {"section"} or (section is not None and not isinstance(section, str)):
            raise HTTPException(400, "请检查要恢复的设置分区。")
        try:
            view, changed = await settings_manager.reset_to_env(context.store, section=section)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return await settings_saved(view, changed, title="已恢复环境变量默认设置")

    @api.post("/settings/tts/test")
    async def test_tts(request: Request) -> dict[str, Any]:
        started = monotonic()
        tts = TTSClient(settings.model_copy(), proxy_manager=proxy_manager)
        audio: dict[str, Any] = {"audio_url": None}
        error = None
        auth_failed = False
        status_code = None
        try:
            raw = await request.body()
            body = _TTSTestRequest.model_validate_json(raw) if raw.strip() else _TTSTestRequest()
            if body.voice is not None:
                try:
                    candidate = settings_manager.voice_candidate(body.voice)
                except ValueError as exc:
                    raise TTSConfigError(str(exc), provider=tts.provider_name()) from None
                tts = TTSClient(candidate, proxy_manager=proxy_manager)
            path = await tts.synthesize(body.text, settings.media_dir, fmt="mp3", strict=True)
            if path.suffix.lower() != ".mp3":
                path.unlink(missing_ok=True)
                raise TTSError(
                    "试听需要 MP3 音频，请安装 FFmpeg 或让 TTS 服务返回 MP3。",
                    provider=tts.provider_name(),
                )
            size = path.stat().st_size
            if not size:
                path.unlink(missing_ok=True)
                raise TTSError("语音合成返回了空音频。", provider=tts.provider_name())
            audio = {
                "audio_url": f"/api/media/{quote(path.name, safe='')}",
                "mime_type": "audio/mpeg",
                "size_bytes": size,
            }
        except ValidationError:
            # Pydantic includes submitted field values in its error strings.
            error = "请检查语音合成测试的文本和设置格式。"
        except TTSError as exc:
            error, auth_failed, status_code = str(exc), exc.auth_failed, exc.status_code
        except (ProxyRequiredError, ProxyValidationError) as exc:
            error = str(exc)
        except ValueError:
            error = "请检查测试文本和语音设置，并输入可朗读的文本。"
        except Exception:
            error = "语音合成测试失败，请检查提供方设置和服务状态。"

        provider = tts.provider_name()
        duration_ms = round((monotonic() - started) * 1000)
        if error is not None:
            await context.store.record_activity(
                level="error" if auth_failed else "warn",
                kind="media",
                title="TTS 密钥无效或已失效" if auth_failed else "语音合成测试失败",
                detail=error,
                channel="web",
                metadata={"provider": provider, "status_code": status_code},
            )
        return {
            "ok": error is None,
            "provider": provider,
            "model": tts.effective_model(),
            "voice": tts.effective_voice(),
            "duration_ms": duration_ms,
            "error": error,
            "auth_failed": auth_failed,
            **audio,
        }

    @api.get("/system/about")
    async def system_about() -> dict[str, Any]:
        return update_checker.build_about_info(
            started_at=context.started_at, channels=context.channels
        ).model_dump(mode="json")

    @api.get("/system/update-check")
    async def system_update_check(force: bool = False) -> dict[str, Any]:
        result = await update_checker.check(force=force)
        return result.model_dump(mode="json")

    def require_acp() -> None:
        if not settings.acp_enabled:
            raise HTTPException(400, "ACP 桥接未启用。")

    def refresh_acp_threads() -> None:
        if bridge_registry is not None:
            for thread in bridge_registry.list():
                context.acp_threads.setdefault(thread.session_id, thread)
                acp_owned.add(thread.session_id)
        # External side chats have a pinned account but no upstream deletion rights.
        for sid in accounts.acp_owners:
            context.acp_threads.setdefault(sid, AcpRemoteThread(session_id=sid))

    async def remove_acp_thread(session_id: str) -> bool:
        if session_id not in context.acp_threads or session_id in acp_busy:
            return False
        acp_busy.add(session_id)
        try:
            if session_id in acp_owned:
                try:
                    async with accounts.use(accounts.acp_owners.get(session_id, PRIMARY)) as owner:
                        await delete_muse_thread(owner.muse, session_id)
                except (MuseError, ProxyRequiredError, ProxyValidationError) as exc:
                    _LOG.warning("ACP bridge upstream cleanup failed (%s)", type(exc).__name__)
                if bridge_registry is not None:
                    bridge_registry.discard(session_id)
                acp_owned.discard(session_id)
            context.acp_threads.pop(session_id, None)
            await accounts.remember_thread(session_id, None)
            return True
        finally:
            acp_busy.discard(session_id)

    @api.get("/acp/status")
    async def acp_status() -> dict[str, Any]:
        refresh_acp_threads()
        async with accounts.use(accounts.routing.current.service) as active:
            gateway = await active.muse.get_status()
        status = AcpBridgeStatus(
            enabled=settings.acp_enabled,
            default_mode=settings.acp_default_mode,
            approval_mode=settings.acp_approval_mode,
            allow_outside_cwd=settings.acp_allow_outside_cwd,
            persist_sessions=settings.acp_persist_sessions,
            warm_pool_size=settings.acp_warm_pool_size,
            compact_threshold_chars=settings.acp_compact_threshold_chars,
            gateway_authenticated=gateway.authenticated,
            mock_mode=settings.muse_connect_mock,
            active_remote_threads=sorted(
                context.acp_threads.values(), key=lambda thread: thread.last_used_at, reverse=True
            ),
        )
        view = status.model_dump(mode="json")
        for thread in view["active_remote_threads"]:
            thread["account_id"] = accounts.acp_owners.get(thread["session_id"], PRIMARY)
        return {
            **view,
            "local_cli_command": "muse-connect acp",
            "remote_bridge_endpoint": "/api/acp",
        }

    @api.post("/acp/sessions")
    async def create_acp_session(body: _CreateChatRequest) -> dict[str, Any]:
        require_acp()
        title = body.title.strip() or "ACP Session"
        try:
            key = accounts.routing.current.service
            async with accounts.acp_account(key) as active:
                thread = await create_muse_thread(active.muse, title)
                await accounts.remember_thread(thread.session_id, key)
        except (MuseError, ProxyRequiredError, ProxyValidationError) as exc:
            raise _acp_gateway_error(exc) from None
        if bridge_registry is not None:
            bridge_registry.put(thread)
        context.acp_threads[thread.session_id] = thread
        acp_owned.add(thread.session_id)
        return {"session": thread.model_dump(mode="json")}

    @api.post("/acp/sessions/{session_id}/prompt")
    async def prompt_acp_session(session_id: str, body: _AcpPromptRequest) -> dict[str, Any]:
        require_acp()
        # Remote callers may only supply inline base64 or Muse sandbox refs, never host paths.
        safe_attachments = [
            att.model_copy(update={"local_path": None}) for att in body.attachments
        ]
        if not body.text.strip() and not safe_attachments:
            raise HTTPException(400, "请输入消息。")
        if session_id not in context.acp_threads:
            refresh_acp_threads()
        if session_id in acp_busy:
            raise HTTPException(409, "该 ACP 会话正在处理请求。")
        acp_busy.add(session_id)
        try:
            key = accounts.acp_owners.get(
                session_id,
                PRIMARY if session_id in context.acp_threads else accounts.routing.current.service,
            )
            async with accounts.acp_account(key) as active:
                reply = await send_muse_prompt(
                    active.muse,
                    session_id,
                    body.text,
                    mode=body.mode,
                    attachments=safe_attachments or None,
                )
                if session_id not in accounts.acp_owners:
                    await accounts.remember_thread(session_id, key)
            # An administrator can prompt an existing side chat. Track that use
            # without granting ACP ownership or permission to delete the chat.
            thread = context.acp_threads.get(session_id) or AcpRemoteThread(session_id=session_id)
            thread.turn_count += 1
            thread.last_used_at = utc_now()
            context.acp_threads[session_id] = thread
            if bridge_registry is not None and session_id in acp_owned:
                bridge_registry.put(thread)
        except (MuseError, ProxyRequiredError, ProxyValidationError) as exc:
            raise _acp_gateway_error(exc) from None
        finally:
            acp_busy.discard(session_id)
        return {"reply": reply.model_dump(mode="json", exclude={"interjected"})}

    @api.delete("/acp/sessions/{session_id}")
    async def delete_acp_session(session_id: str) -> dict[str, Any]:
        refresh_acp_threads()
        if session_id in acp_busy:
            raise HTTPException(409, "该 ACP 会话正在处理请求。")
        await remove_acp_thread(session_id)
        return {"ok": True, "session_id": session_id}

    @api.post("/acp/cleanup")
    async def cleanup_acp_sessions(body: _AcpCleanupRequest | None = None) -> dict[str, Any]:
        refresh_acp_threads()
        cutoff = utc_now() - THREAD_IDLE_AGE
        candidates = [
            thread.session_id
            for thread in context.acp_threads.values()
            if (body is not None and body.all) or thread.last_used_at <= cutoff
        ]
        removed = 0
        for session_id in candidates:
            thread = context.acp_threads.get(session_id)
            if thread is not None and ((body is not None and body.all) or thread.last_used_at <= cutoff):
                removed += await remove_acp_thread(session_id)
        return {"ok": True, "removed": removed}

    @api.post("/channels/telegram/sync-commands")
    async def sync_telegram_commands() -> dict[str, Any]:
        adapter = context.channels.get(ChannelType.TELEGRAM)
        status = adapter.status() if adapter is not None else None
        if adapter is None or status is None or not (status.enabled and status.connected):
            raise HTTPException(400, "Telegram 渠道未启用或未连接。")
        return await adapter.sync_commands()

    @api.get("/info/overview")
    async def info_overview(context: AppContext = Depends(selected)) -> dict[str, Any]:
        gateway = await context.muse.get_status()
        muse = MuseOverviewInfo()
        if gateway.authenticated:
            try:
                muse = await context.muse.get_overview_info()
            except MuseError:
                pass
            # The request may have filled in the identity or detected an expired cookie.
            gateway = await context.muse.get_status()
        bindings = await context.store.list_bindings()
        return {
            "version": __version__,
            "mock_mode": settings.muse_connect_mock,
            "started_at": context.started_at.isoformat().replace("+00:00", "Z"),
            "uptime_sec": max(0, int((utc_now() - context.started_at).total_seconds())),
            "gateway": gateway,
            "muse": muse,
            "channels": channel_statuses(),
            "proxy": proxy_manager.summary().model_dump(mode="json"),
            "media": media_status(),
            "active_bindings_count": len(bindings),
            "bindings": bindings,
        }

    @api.get("/info/tasks")
    async def info_tasks(context: AppContext = Depends(selected)) -> dict[str, Any]:
        return {"tasks": await context.muse.list_tasks()}

    @api.get("/info/goals")
    async def info_goals(context: AppContext = Depends(selected)) -> dict[str, Any]:
        return {"goals": await context.muse.list_goals()}

    @api.get("/info/mail")
    async def info_mail(
        limit: int = Query(10, ge=1, le=50),
        context: AppContext = Depends(selected),
    ) -> MuseMailInfo:
        return await context.muse.get_mail_info(limit=limit)

    @api.get("/info/connectors")
    async def info_connectors(
        connected_only: bool = Query(True),
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        return {"connectors": await context.muse.list_connectors(connected_only=connected_only)}

    @api.get("/info/activity")
    async def info_activity(
        limit: int = Query(15, ge=1, le=50),
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        return {"activities": await context.muse.list_cloud_activity(limit=limit)}

    @api.get("/info/files")
    async def info_files(
        session_id: str | None = None,
        limit: int = Query(20, ge=1, le=100),
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        session_id = session_id or None
        return {
            "session_id": session_id,
            "files": await context.muse.list_session_files(session_id=session_id, limit=limit),
        }

    @api.post("/info/files/upload")
    async def upload_info_files(
        request: Request,
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "multipart/form-data":
            raise HTTPException(415, "请使用 multipart/form-data 上传文件。")
        async with request.form() as form:
            files = form.getlist("files")
            if not files or any(not isinstance(file, UploadFile) for file in files):
                raise HTTPException(400, "请选择要上传的文件。")
            saved = await run_in_threadpool(_save_uploads, files, context.settings.media_dir)
        media_dir = context.settings.media_dir.resolve()
        uploaded = []
        for item in saved:
            if not item.local_path:
                continue
            path = Path(item.local_path)
            info = await context.muse.upload_file(
                path, item.filename, mime_type=item.mime_type
            )
            if info.url is None and path.resolve().parent == media_dir:
                info = info.model_copy(
                    update={"url": "/api/media/" + quote(path.name, safe="")}
                )
            uploaded.append(info)
        await context.store.record_activity(
            level="success",
            kind="media",
            title="已上传文件至 Muse 工作区",
            detail="、".join(file.filename for file in uploaded[:5]),
            channel="web",
            metadata={"count": len(uploaded)},
        )
        return {"files": [file.model_dump(mode="json") for file in uploaded]}

    @api.get("/info/search")
    async def info_search(
        q: str = Query(""),
        session_id: str | None = None,
        limit: int = Query(15, ge=1, le=50),
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        query = q.strip()
        if not query:
            raise HTTPException(400, "请输入搜索关键词。")
        session_id = session_id or None
        return {
            "query": query,
            "session_id": session_id,
            "hits": await context.muse.search_messages(query, session_id=session_id, limit=limit),
        }

    @api.get("/proxy")
    async def get_proxy() -> dict[str, Any]:
        return proxy_manager.to_view().model_dump(mode="json")

    @api.put("/proxy")
    async def update_proxy(request: Request) -> dict[str, Any]:
        payload = await _read_proxy_update(request)
        assert payload is not None
        try:
            view = await proxy_manager.update(context.store, payload)
        except ProxyValidationError as exc:
            raise HTTPException(400, str(exc)) from None
        details = [
            f"全局代理：{view.default_proxy_masked or '未配置'}",
            f"仅走代理：{'开启' if view.proxy_only else '关闭'}",
            *(
                f"{scope}：{rule.url_masked}"
                for scope, rule in view.services.items()
                if rule.mode == "custom"
            ),
        ]
        await context.store.record_activity(
            kind="network",
            title="已更新网络代理配置",
            detail=" · ".join(details),
            channel="web",
        )
        return {"ok": True, "proxy": view.model_dump(mode="json")}

    @api.post("/proxy/reset")
    async def reset_proxy() -> dict[str, Any]:
        view = await proxy_manager.reset_to_env(context.store)
        await context.store.record_activity(
            kind="network", title="已恢复环境变量代理默认配置", channel="web"
        )
        return {"ok": True, "proxy": view.model_dump(mode="json")}

    @api.post("/proxy/test")
    async def test_proxy(request: Request) -> dict[str, Any]:
        candidate = await _read_proxy_update(request, optional=True)
        try:
            result = await proxy_manager.test_connectivity(candidate)
        except ProxyValidationError as exc:
            raise HTTPException(400, str(exc)) from None
        return result.model_dump(mode="json")

    def wake_watcher() -> None:
        if wake := getattr(context.watcher, "wake", None):
            wake()

    async def push_config_response() -> dict[str, Any]:
        watchers = [ctx.watcher for ctx in accounts.im_contexts()]
        bindings = await accounts.im_bindings()
        last_poll_at = max(
            (ts for w in watchers if (ts := getattr(w, "last_poll_at", None))), default=None
        )
        errors = [w.last_error for w in watchers if getattr(w, "last_error", None)]
        if len(watchers) < len(accounts.routing.current.im_accounts()):
            errors.append("部分渠道的 Muse 账号需要重新登录。")
        targets = push_manager.resolve_targets(context.channels, known_bindings=bindings)
        return {
            "config": push_manager.config.model_dump(mode="json"),
            "channels": push_manager.channel_diagnostics(context.channels, known_bindings=bindings),
            "resolved_targets": targets,
            "watcher": {
                "poll_interval_sec": getattr(
                    watchers[0], "poll_interval", settings.muse_watch_interval_sec
                )
                if watchers
                else settings.muse_watch_interval_sec,
                "last_poll_at": (
                    last_poll_at.isoformat().replace("+00:00", "Z") if last_poll_at else None
                ),
                "last_error": "；".join(dict.fromkeys(errors)) or None,
                "watched_sessions": sum(getattr(w, "watched_sessions_count", 0) for w in watchers),
                "forwarded_count": sum(getattr(w, "forwarded_count", 0) for w in watchers),
            },
            "persisted": push_manager.persisted,
        }

    @api.get("/push/config")
    async def get_push_config() -> dict[str, Any]:
        return await push_config_response()

    @api.put("/push/config")
    async def update_push_config(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            config = await push_manager.update(context.store, patch)
        except ValidationError as exc:
            field = ".".join(map(str, exc.errors(include_input=False)[0]["loc"]))
            raise HTTPException(400, f"请检查推送配置字段 {field}。") from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        for active in accounts.im_contexts():
            if wake := getattr(active.watcher, "wake", None):
                wake()
        await context.store.record_activity(
            kind="push",
            title="已更新主动推送配置",
            detail=f"推送{'已开启' if config.enabled else '已关闭'}，共 {len(config.routes)} 条订阅",
            channel="web",
        )
        return await push_config_response()

    @api.post("/push/send")
    async def send_push(body: _PushSendRequest) -> dict[str, Any]:
        try:
            return await context.router.send_proactive_manual(
                body.text,
                channels=body.channels,
                route_ids=body.route_ids,
                include_prefix=body.include_prefix,
                target=body.target,
                known_bindings=await accounts.im_bindings(),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @api.post("/push/poll-now")
    async def poll_push_now() -> dict[str, Any]:
        watchers = [ctx.watcher for ctx in accounts.im_contexts()]
        if len(watchers) != len(accounts.routing.current.im_accounts()):
            raise HTTPException(503, "部分渠道的 Muse 账号需要重新登录。")
        if not all(hasattr(w, "poll_now") for w in watchers):
            raise HTTPException(503, "当前 Muse 监听器暂不支持立即轮询。")
        results = await asyncio.gather(*(w.poll_now() for w in watchers))
        return {
            "ok": all(r["ok"] for r in results),
            "forwarded": sum(r["forwarded"] for r in results),
            "watched_sessions": sum(r["watched_sessions"] for r in results),
            "last_poll_at": max(
                (r["last_poll_at"] for r in results if r["last_poll_at"]), default=None
            ),
            "error": "；".join(dict.fromkeys(r["error"] for r in results if r["error"])) or None,
        }

    @api.post("/cookie")
    async def update_cookie(request: Request) -> dict[str, Any]:
        try:
            body = _CookieRequest.model_validate(await _read_settings_payload(request))
        except ValidationError:
            raise HTTPException(422, "请提交有效的 Muse Cookie。") from None
        if not body.cookie.strip():
            raise HTTPException(400, "请输入包含 hatch_sess 的 Muse Cookie。")
        try:
            gateway = await accounts.update_service(body.cookie, body.expected_vm)
        except ValueError as exc:
            raise HTTPException(400, "Cookie 格式有误，请检查 hatch_sess。") from exc
        except MuseAuthError:
            raise
        except MuseError as exc:
            if isinstance(exc.__cause__, ProxyRequiredError):
                raise HTTPException(400, str(exc.__cause__)) from None
            raise HTTPException(400, "Muse Cookie 验证失败，请检查网络连接后重试。") from exc
        if not gateway.authenticated:
            raise MuseAuthError("Muse Cookie validation failed")
        wake_watcher()
        await context.store.record_activity(
            level="success", kind="auth", title="Muse Cookie 已更新", channel="web"
        )
        return {"ok": True, "gateway": gateway}

    @api.get("/chats")
    async def chats(
        include_archived: bool = False,
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        read_all = getattr(context.muse, "list_console_sessions", None)
        return {
            "sessions": await read_all() if include_archived and read_all else await context.muse.list_sessions(),
            "bindings": await context.store.list_bindings(),
        }

    @api.post("/chats")
    async def create_chat(
        body: _CreateChatRequest,
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        session = await context.muse.create_session(body.title)
        await context.store.record_activity(
            kind="session", title="已新建侧边对话", channel="web", session_id=session.session_id
        )
        return {"session": session}

    @api.post("/chats/action")
    async def chat_action(
        request: Request,
        body: _ChatActionRequest,
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        read_all = getattr(context.muse, "list_console_sessions", None)
        update = getattr(context.muse, "update_session", None)
        if not read_all or not update:
            raise HTTPException(501, "当前网关未提供会话管理。")
        sid, action, title = body.session_id.strip(), body.action, body.title.strip()
        if not sid:
            raise HTTPException(400, "请选择侧边对话。")
        if action == "rename" and not title:
            raise HTTPException(400, "请填写对话名称。")
        current = next((s for s in await read_all() if s.session_id == sid and not s.is_main), None)
        if current is None:
            raise HTTPException(404, "找不到该侧边对话。")
        if current.archived != (action == "unarchive"):
            raise HTTPException(409, "该对话的归档状态已变化，请刷新后再试。")
        if action == "archive":
            refresh_acp_threads()
            if any(b.muse_session_id == sid for b in await context.store.list_bindings()):
                raise HTTPException(409, "该对话仍绑定 IM 聊天，请先切换绑定。")
            key = account_id(request)
            engine = await accounts.engine(key)
            if (
                sid in app.state.context.acp_threads
                and accounts.acp_owners.get(sid, PRIMARY) == key
            ) or any(row["session_id"] == sid for row in await engine.sessions.visible()):
                raise HTTPException(409, "该对话正由 ACP 或 API 使用，请先结束对应会话。")
            if context.router.session_busy(sid):
                raise HTTPException(409, "Muse 正在回复，请稍后归档。")

        await update(sid, action, title)
        # Read the upstream state instead of assuming that the write took effect.
        sessions = await read_all()
        saved = next((s for s in sessions if s.session_id == sid), None)
        if not saved or not {
            "rename": saved.title == title,
            "pin": saved.pinned,
            "unpin": not saved.pinned,
            "archive": saved.archived,
            "unarchive": not saved.archived,
        }[action]:
            raise HTTPException(502, "暂未确认更新结果，请刷新对话列表。")
        if action in {"rename", "archive", "unarchive"}:
            await context.router.sync_console_session(saved)
        label = {
            "rename": "对话已重命名",
            "pin": "对话已置顶",
            "unpin": "对话已取消置顶",
            "archive": "对话已归档",
            "unarchive": "对话已恢复",
        }[action]
        await context.store.record_activity(
            kind="session", title=label, channel="web", session_id=sid
        )
        return {"sessions": sessions}

    @api.get("/chats/messages")
    async def messages(
        session_id: str | None = None,
        limit: int = Query(40, ge=1),
        before_seq: int | None = Query(None, ge=1),
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        session_id = session_id or None
        if before_seq is None:
            history = await context.muse.get_history(session_id=session_id, limit=limit)
        else:
            read_before = getattr(context.muse, "get_history_before", None)
            if read_before is None:
                raise HTTPException(501, "当前网关未提供历史消息分页。")
            history = await read_before(session_id, limit, before_seq=before_seq)
        media_dir = context.settings.media_dir.resolve()
        return {
            "session_id": session_id,
            "messages": [_message_json(message, media_dir) for message in history],
        }

    @api.post("/chat/send")
    async def send_chat(
        request: Request,
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        body, attachments = await _read_send(request, context)
        reply = await context.router.send_from_web(
            body.text,
            session_id=body.session_id or None,
            attachments=attachments or None,
            interject=settings.muse_interject_enabled,
        )
        return {
            "reply": _reply_json(reply, context.settings.media_dir.resolve()),
            "interjected": reply.interjected,
        }

    @api.get("/approvals")
    async def approvals(context: AppContext = Depends(selected)) -> dict[str, Any]:
        read = getattr(context.watcher, "read_approvals", context.muse.list_pending_approvals)
        try:
            return {"approvals": await read()}
        except ApprovalReadError as exc:
            delay = context.watcher.approvals.retry_in
            raise HTTPException(
                504 if exc.timeout else 503,
                f"{exc}，后台将自动重试。",
                headers={"Retry-After": str(delay)},
            ) from None

    @api.post("/approvals/{approval_id}/decide")
    async def decide_approval(
        approval_id: str,
        body: _DecisionRequest,
        context: AppContext = Depends(selected),
    ) -> dict[str, Any]:
        if not body.decision.strip():
            raise HTTPException(400, "请选择审批决定。")
        approval = await context.router.decide_approval(
            approval_id, body.decision, channel=ChannelType.WEB
        )
        return {"approval": approval}

    @api.get("/activities")
    async def activities(
        request: Request,
        limit: int = Query(100, ge=1),
    ) -> dict[str, Any]:
        rows, _ = await accounts.history(account_id(request), min(limit, MAX_EVENTS))
        return {"activities": rows}

    async def export_logs(request: Request, ids: list[int] | None = None) -> Response:
        key = account_id(request)
        rows, active = await accounts.history(key, MAX_EVENTS)
        report = await support_report(
            rows,
            ids,
            active,
            service=key == accounts.routing.current.service,
            mock=settings.muse_connect_mock,
        )
        filename = report["exported_at"].strftime("MuseConnect-%Y%m%d-%H%M%SZ.json")
        return Response(
            json.dumps(jsonable_encoder(report), ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @api.get("/activities/export")
    async def export_history(request: Request) -> Response:
        return await export_logs(request)

    @api.post("/activities/export")
    async def export_selection(request: Request, body: _LogSelection) -> Response:
        return await export_logs(request, body.ids)

    @app.get("/api/events", dependencies=[Depends(require_stream_admin)])
    async def events(context: AppContext = Depends(selected)) -> StreamingResponse:
        return StreamingResponse(
            _activity_stream(context.store),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/api/media/{filename}", dependencies=[Depends(require_stream_admin)])
    async def media(
        filename: str,
        context: AppContext = Depends(selected),
    ) -> FileResponse:
        path = _path_inside(context.settings.media_dir.resolve(), filename)
        if not path.is_file():
            raise HTTPException(404, "文件不存在。")
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        inline = (
            mime_type.startswith(("image/", "audio/", "video/")) and mime_type != "image/svg+xml"
        )
        return FileResponse(
            path,
            media_type=mime_type,
            filename=path.name,
            content_disposition_type="inline" if inline else "attachment",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    @api.post("/mock/trigger")
    async def mock_trigger(
        body: _MockRequest,
        context: AppContext = Depends(selected),
    ) -> dict[str, bool]:
        if not settings.muse_connect_mock:
            raise HTTPException(404, "模拟模式未启用。")
        muse = cast("MockMuseGateway", context.muse)
        if body.kind == "proactive":
            muse.enqueue_proactive_message(body.text)
        else:
            muse.enqueue_approval(body.title, body.text)
        await context.watcher.poll_once()
        return {"ok": True}

    async def dispatch_webhook(
        request: Request, channel: ChannelType, unavailable: str
    ) -> JSONResponse:
        adapter = context.channels.get(channel)
        handle_webhook = getattr(adapter, "handle_webhook", None)
        if handle_webhook is None:
            raise HTTPException(404, unavailable)
        raw_body = await request.body()
        status_code, payload = await handle_webhook(raw_body, dict(request.headers))
        return JSONResponse(content=payload, status_code=status_code)

    @app.post("/webhooks/qq-bot")
    async def qq_bot_webhook(request: Request) -> JSONResponse:
        return await dispatch_webhook(request, ChannelType.QQ_BOT, "官方 QQ Bot 渠道未启用。")

    @app.post("/webhooks/feishu")
    async def feishu_webhook(request: Request) -> JSONResponse:
        return await dispatch_webhook(request, ChannelType.FEISHU, "飞书渠道未启用。")

    @app.websocket("/onebot/v11/ws")
    async def reverse_ws(websocket: WebSocket) -> None:
        onebot = context.channels.get(ChannelType.QQ)
        handle_reverse_ws = getattr(onebot, "handle_reverse_ws", None)
        if handle_reverse_ws is None:
            handle_reverse_ws = getattr(context.onebot_adapter, "handle_reverse_ws", None)
        if handle_reverse_ws is None:
            await websocket.close(code=1008)
            return
        await handle_reverse_ws(websocket)

    api.include_router(compat_routes.admin_router(compat, accounts.admin_engine))
    app.include_router(api)
    app.include_router(compat_routes.public_router(compat, context.started_at, accounts.api_engine))

    @app.get("/{path:path}", include_in_schema=False, response_model=None)
    async def spa(path: str) -> FileResponse | HTMLResponse | JSONResponse:
        prefix, _, rest = path.partition("/")
        if prefix == "v1":
            return compat_routes.missing_route(rest)
        if prefix in {"api", "onebot"}:
            raise HTTPException(404, "接口不存在。")
        candidate = _path_inside(static_dir, path)
        if candidate.is_file():
            return FileResponse(candidate)
        index = _path_inside(static_dir, "index.html")
        if index.is_file():
            if path.startswith("assets/"):
                raise HTTPException(404, "文件不存在。")
            return FileResponse(index)
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>MuseConnect</title>'
            "<h1>Web 控制台尚未构建</h1><p>请构建 web/ 前端，或使用包含前端的 Docker 镜像。</p></html>"
        )

    return app
