"""Interactive Muse sign-in in a fresh, application-owned browser."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException

from muse_connect.muse.gateway import _cookie_header, parse_cookie_input
from muse_connect.proxy import ProxyManager, ProxyRequiredError, ProxyValidationError

MUSE_SITE = "https://muse.ai/"
_DOCKER_DRIVER = "http://muse-browser:4444"


def browser_mode() -> str:
    requested = os.getenv("MUSE_BROWSER_LOGIN", "").strip().lower() or "auto"
    if requested != "auto":
        return requested
    if sys.platform == "win32":
        for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            directory = os.getenv(root)
            if directory and (Path(directory) / "Google/Chrome/Application/chrome.exe").is_file():
                return "chrome"
        return "edge"
    if sys.platform == "darwin":
        return (
            "edge"
            if not Path("/Applications/Google Chrome.app").exists()
            and Path("/Applications/Microsoft Edge.app").exists()
            else "chrome"
        )
    if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return "headless"
    return (
        "edge" if shutil.which("microsoft-edge") and not shutil.which("google-chrome") else "chrome"
    )


def login_proxy(manager: ProxyManager) -> str | None:
    try:
        proxy = manager.resolve("muse", target_url=MUSE_SITE)
    except (ProxyRequiredError, ProxyValidationError):
        raise HTTPException(409, "请先检查 Muse 代理配置。") from None
    if proxy:
        parts = urlsplit(proxy)
        if parts.username is not None or parts.password is not None:
            raise HTTPException(409, "请为 Muse 选择无需密码的代理，再重新登录。")
        proxy = proxy.replace("socks5h://", "socks5://", 1)
    return proxy


class LoginWindow:
    """Use the stock browser UI, never a console-hosted password form or an existing profile."""

    def __init__(self, mode: str, proxy: str | None):
        self.mode = mode
        self.proxy = proxy
        self.driver: Any = None

    def open(self) -> None:
        from selenium import webdriver
        from selenium.webdriver.common.proxy import Proxy
        from selenium.webdriver.remote.client_config import ClientConfig

        # WebDriver's debug transport may include response bodies and login URLs.
        logging.getLogger("selenium.webdriver.remote.remote_connection").setLevel(logging.WARNING)
        options = webdriver.EdgeOptions() if self.mode == "edge" else webdriver.ChromeOptions()
        options.page_load_strategy = "none"
        options.add_argument("--no-first-run")
        options.add_argument("--disable-sync")
        options.add_experimental_option(
            "prefs",
            {
                "credentials_enable_service": False,
                "profile.password_manager_enabled": False,
                "profile.default_content_setting_values.automatic_downloads": 2,
            },
        )
        if self.proxy:
            options.add_argument(f"--proxy-server={self.proxy}")
            options.add_argument("--proxy-bypass-list=<-loopback>")
            options.add_argument("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
        if self.mode in ("docker", "embedded"):
            options.add_argument("--start-maximized")
            # Keep driver control traffic on the private Compose network.
            config = ClientConfig(
                remote_server_addr=_DOCKER_DRIVER,
                timeout=35,
                proxy=Proxy(raw={"proxyType": "direct"}),
            )
            self.driver = webdriver.Remote(
                command_executor=_DOCKER_DRIVER, options=options, client_config=config
            )
        else:
            edge = self.mode == "edge"
            path = shutil.which("msedgedriver" if edge else "chromedriver")
            if not path:
                from selenium.webdriver.common.selenium_manager import SeleniumManager

                args = [
                    "--browser",
                    "edge" if edge else "chrome",
                    "--avoid-browser-download",
                    "--avoid-stats",
                    "--timeout",
                    "35",
                ]
                if self.proxy:
                    if urlsplit(self.proxy).scheme not in ("http", "https"):
                        raise HTTPException(503, "使用 SOCKS 代理时请先将浏览器驱动加入 PATH。")
                    args.extend(["--proxy", self.proxy])
                try:
                    paths = SeleniumManager().binary_paths(args)
                except Exception:
                    raise HTTPException(
                        503, "获取浏览器驱动失败，请检查浏览器和网络后重试。"
                    ) from None
                path = paths["driver_path"]
                if not path or not paths["browser_path"]:
                    raise HTTPException(503, "未找到匹配的浏览器，请检查安装后重试。")
                options.binary_location = paths["browser_path"]
            options.ignore_local_proxy_environment_variables()
            service = webdriver.EdgeService if edge else webdriver.ChromeService
            launch = webdriver.Edge if edge else webdriver.Chrome
            self.driver = launch(options=options, service=service(executable_path=path))
        self.driver.get(MUSE_SITE)

    def is_open(self) -> bool:
        return bool(self.driver.window_handles)

    def authorize(self) -> str | None:
        # Only the new sign-in session requested by the administrator is eligible.
        url = urlsplit(self.driver.current_url)
        if url.scheme != "https" or url.netloc != "muse.ai":
            return None
        session = self.driver.get_cookie("hatch_sess")
        if not session or session.get("domain") not in ("muse.ai", ".muse.ai"):
            return None
        return _cookie_header(parse_cookie_input(json.dumps({"hatch_sess": session["value"]})))

    def close(self) -> None:
        if self.driver is not None:
            with suppress(Exception):
                self.driver.quit()
            self.driver = None
