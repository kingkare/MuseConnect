"""Optional, interactive Muse sign-in. Only a fresh application-owned browser is used."""

from __future__ import annotations

import json
import logging
import shutil
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException

from muse_connect.muse.gateway import _cookie_header, parse_cookie_input
from muse_connect.proxy import ProxyManager, ProxyRequiredError, ProxyValidationError

MUSE_SITE = "https://muse.ai/"
_DOCKER_DRIVER = "http://muse-browser:4444"


def login_proxy(manager: ProxyManager) -> str | None:
    try:
        proxy = manager.resolve("muse", target_url=MUSE_SITE)
    except (ProxyRequiredError, ProxyValidationError):
        raise HTTPException(409, "请先检查 Muse 代理配置。") from None
    if proxy:
        parts = urlsplit(proxy)
        if parts.username is not None or parts.password is not None:
            raise HTTPException(409, "浏览器登录暂不支持带密码的代理，请使用手动导入。")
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
        if self.mode == "docker":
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
                if self.proxy:
                    raise HTTPException(503, "使用代理时请预先安装匹配的 WebDriver 并加入 PATH。")
                from selenium.webdriver.common.selenium_manager import SeleniumManager

                paths = SeleniumManager().binary_paths(
                    [
                        "--browser",
                        "edge" if edge else "chrome",
                        "--avoid-browser-download",
                        "--avoid-stats",
                    ]
                )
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
        # Called only on the owner's explicit verification action. The isolated
        # session stays server-side and goes straight to the existing SDK login.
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
