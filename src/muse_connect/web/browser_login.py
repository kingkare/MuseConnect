"""One short-lived browser sign-in per console, bound to a single target and ticket."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from importlib.util import find_spec
from math import ceil
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket
from starlette.requests import HTTPConnection

from muse_connect.muse.base import MuseAuthError, MuseError
from muse_connect.web.accounts import PRIMARY, AccountManager, _label
from muse_connect.web.login_display import LoginDisplay
from muse_connect.web.login_window import LoginWindow, browser_mode, login_proxy

LOGIN_SECONDS = 300
CHECK_INTERVAL = 1.0
_LOCAL = {"localhost", "127.0.0.1", "::1"}


@dataclass
class _Attempt:
    target: str | None
    profile_id: str
    origin: str
    automatic: bool
    display: LoginDisplay = field(default_factory=LoginDisplay)
    ticket: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    deadline: float = field(default_factory=lambda: monotonic() + LOGIN_SECONDS)
    phase: str = "opening"
    error: str = ""
    identity: str = ""
    vm_id: str = ""
    credential: str = field(default="", repr=False)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.deadline - monotonic())

    def stop(self, message: str = "") -> None:
        self.phase = "failed" if message else "cancelled"
        self.error = message
        self.credential = ""
        self.display.stop()
        self.wake.set()

    def view(self) -> dict:
        result = {"phase": self.phase, "remaining": ceil(self.remaining), "error": self.error}
        if self.phase == "ready":
            result.update(identity=self.identity, vm_id=self.vm_id)
        return result


class BrowserLogins:
    def __init__(self, accounts: AccountManager):
        self.accounts = accounts
        self.mode = "mock" if accounts.mock else browser_mode()
        self.active: _Attempt | None = None

    def unavailable(self, request: HTTPConnection) -> str:
        if self.accounts.mock:
            return ""
        if self.mode == "headless":
            return "当前服务没有图形桌面，请使用包含登录窗口的标准 Compose 部署。"
        if self.mode not in ("chrome", "edge", "docker", "embedded"):
            return "该实例已关闭网页登录。"
        local = request.url.hostname in _LOCAL
        if self.mode in ("docker", "embedded"):
            if self.accounts.service.settings.admin_token in (
                "",
                "change-me-to-a-strong-random-token",
            ):
                return "请先设置独立的管理员令牌并重启服务。"
            if not local and (self.mode == "docker" or request.url.scheme not in ("https", "wss")):
                return (
                    "请通过 HTTPS 访问控制台，或在本机通过 localhost 登录。"
                    if self.mode == "embedded"
                    else "请通过 localhost 访问独立登录桌面。"
                )
        elif not local or not request.client or request.client.host not in _LOCAL:
            return "请在运行 MuseConnect 的电脑上打开本机控制台。"
        if not find_spec("selenium"):
            return "登录依赖缺失，请更新服务并重启。"
        return ""

    async def close(self) -> None:
        if attempt := self.active:
            attempt.stop()
            if attempt.task:
                await attempt.task
        self.active = None

    async def start(self, target: str | None, origin: str, automatic: bool) -> dict:
        if target is not None:
            if not target:
                raise HTTPException(400, "请选择要更新的账号。")
            if not any(row["id"] == target for row in await self.accounts.list()):
                raise HTTPException(404, "账号已移除，请重新选择。")
        proxy = None if self.accounts.mock else login_proxy(self.accounts.proxy)
        if self.active:
            previous = self.active
            if previous.phase not in ("failed", "cancelled") and previous.remaining:
                raise HTTPException(409, "已有登录窗口，请先完成或取消上一次登录。")
            if previous.phase == "saving":
                raise HTTPException(409, "登录正在保存。")
            if previous.task and not previous.task.done():
                raise HTTPException(409, "上一个窗口正在关闭，请稍后再试。")
        attempt = _Attempt(
            target, target or uuid4().hex, origin, automatic and not self.accounts.mock
        )
        self.active = attempt
        attempt.task = asyncio.create_task(self._run(attempt, proxy), name="muse-browser-login")
        return {"ticket": attempt.ticket, **attempt.view()}

    def lookup(self, request: Request) -> _Attempt:
        attempt = self.active
        ticket = request.headers.get("x-muse-login", "")
        if (
            not attempt
            or attempt.origin != request.headers.get("origin")
            or not ticket.isascii()
            or not secrets.compare_digest(attempt.ticket, ticket)
        ):
            raise HTTPException(404, "未找到本次登录，请重新开始。")
        if not attempt.remaining and attempt.phase != "saving":
            attempt.stop()
            raise HTTPException(410, "登录已超时，请重新开始。")
        return attempt

    async def screen(self, socket: WebSocket) -> None:
        attempt = self.active
        scheme = "https" if socket.url.scheme == "wss" else "http"
        origin = f"{scheme}://{socket.url.netloc}"
        if (
            self.mode != "embedded"
            or self.unavailable(socket)
            or socket.headers.get("origin") != origin
            or not attempt
            or attempt.origin != origin
            or attempt.phase != "waiting"
            or not attempt.remaining
        ):
            await socket.close(code=1008)
            return
        await attempt.display.connect(socket)

    async def _run(self, attempt: _Attempt, proxy: str | None) -> None:
        window = None if self.accounts.mock else LoginWindow(self.mode, proxy)
        try:
            if window:
                await asyncio.to_thread(window.open)
            if attempt.phase != "opening":
                return
            attempt.phase = "waiting"
            while attempt.remaining and attempt.phase in ("waiting", "checking"):
                explicit = attempt.phase == "checking"
                if explicit or attempt.automatic:
                    if window and login_proxy(self.accounts.proxy) != proxy:
                        raise HTTPException(409, "代理配置已变化，请重新登录。")
                    credential = (
                        await asyncio.to_thread(window.authorize)
                        if window
                        else "mock-" + attempt.profile_id
                    )
                    if attempt.phase not in ("checking", "waiting") or not attempt.remaining:
                        return
                    if not credential and explicit:
                        attempt.phase = "waiting"
                        attempt.error = "请在登录窗口完成登录，回到 Muse 后再核对。"
                    if credential:
                        attempt.phase = "checking"
                        attempt.error = ""
                        attempt.display.stop()
                        # Release the temporary login desktop before opening an SDK
                        # connection. A slow VM should not keep a signed-in window open.
                        if window:
                            await asyncio.to_thread(window.close)
                            window = None
                            if attempt.phase != "checking" or not attempt.remaining:
                                return
                        status = await self.accounts.preview_login(
                            attempt.target, attempt.profile_id, credential
                        )
                        if attempt.phase != "checking" or not attempt.remaining:
                            return
                        attempt.identity, attempt.vm_id = status.identity, status.vm_id
                        attempt.credential = credential
                        del credential
                        attempt.wake.clear()
                        attempt.phase = "ready"
                        break
                try:
                    interval = CHECK_INTERVAL if attempt.automatic else 2
                    async with asyncio.timeout(min(attempt.remaining, interval)):
                        await attempt.wake.wait()
                    attempt.wake.clear()
                except TimeoutError:
                    if (
                        window
                        and not attempt.automatic
                        and not await asyncio.to_thread(window.is_open)
                    ):
                        attempt.stop("登录窗口已关闭，请重新开始。")
                        return
        except HTTPException as exc:
            attempt.stop(exc.detail)
        except MuseAuthError:
            attempt.stop("Muse 登录未通过验证，请重新登录。")
        except MuseError:
            attempt.stop("暂时无法连接 Muse，请检查网络后重试。")
        except Exception:
            # Driver exceptions may contain login URLs, user data or transport details.
            if attempt.phase != "cancelled":
                attempt.stop("登录窗口已关闭或暂时无法打开，请重试。")
        finally:
            attempt.display.stop()
            if window:
                await asyncio.to_thread(window.close)
        if attempt.phase == "ready":
            try:
                await asyncio.wait_for(attempt.wake.wait(), attempt.remaining)
            except TimeoutError:
                if attempt.phase == "ready":
                    attempt.stop()

    async def confirm(self, attempt: _Attempt, label: str) -> dict:
        if not attempt.remaining:
            raise HTTPException(410, "登录已超时，请重新开始。")
        if attempt.phase != "ready" or not attempt.credential:
            raise HTTPException(409, "请先核对本次登录的账号。")
        label = _label(label)
        attempt.phase = "saving"
        cookie, attempt.credential = attempt.credential, ""
        try:
            if attempt.target == PRIMARY:
                status = await self.accounts.update_service(cookie, attempt.vm_id)
                if not status.authenticated:
                    raise MuseAuthError("未通过验证。")
                ctx = self.accounts.service
                ctx.watcher.wake()
                await ctx.store.record_activity(
                    level="success", kind="auth", title="Muse 登录已更新", channel="web"
                )
                key = PRIMARY
            else:
                body = {"cookie": cookie}
                if attempt.target is None:
                    body["label"] = label
                key = await self.accounts.save(
                    body, attempt.target, new_id=attempt.profile_id, verified_vm=attempt.vm_id
                )
            return {"id": key, "accounts": await self.accounts.list()}
        finally:
            attempt.stop()

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/browser-login")

        @router.get("")
        async def options(request: Request, response: Response) -> dict:
            response.headers["Cache-Control"] = "no-store"
            error = self.unavailable(request)
            return {"mode": self.mode if not error else "off", "error": error}

        @router.post("/{action}")
        async def operate(action: str, request: Request, response: Response) -> dict:
            response.headers["Cache-Control"] = "no-store"
            if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
                raise HTTPException(403, "请从当前控制台发起登录。")
            if reason := self.unavailable(request):
                raise HTTPException(503, reason)
            if action == "start":
                try:
                    body = await request.json()
                    target = body["target"]
                    automatic = body.get("automatic", False)
                except (ValueError, TypeError, KeyError):
                    raise HTTPException(400, "请选择登录目标。") from None
                if (target is not None and not isinstance(target, str)) or type(
                    automatic
                ) is not bool:
                    raise HTTPException(400, "请选择登录目标。")
                return await self.start(target, request.headers["origin"], automatic)
            attempt = self.lookup(request)
            if action == "status":
                return attempt.view()
            if action == "screen" and self.mode == "embedded":
                if attempt.phase != "waiting":
                    raise HTTPException(409, "当前登录窗口已关闭。")
                return {"grant": attempt.display.issue()}
            if action == "verify":
                if attempt.phase != "waiting":
                    raise HTTPException(409, "请等待登录窗口就绪。")
                attempt.error = ""
                attempt.phase = "checking"
                attempt.wake.set()
                return attempt.view()
            if action == "confirm":
                try:
                    body = await request.json()
                except ValueError:
                    raise HTTPException(400, "请检查账号备注。") from None
                if not isinstance(body, dict):
                    raise HTTPException(400, "请检查账号备注。")
                return await self.confirm(attempt, body.get("label", ""))
            if action == "cancel":
                if attempt.phase == "saving":
                    raise HTTPException(409, "登录正在保存。")
                attempt.stop()
                if attempt.task:
                    await asyncio.wait([attempt.task], timeout=1)
                return {"ok": True}
            raise HTTPException(404, "登录操作不存在。")

        return router
