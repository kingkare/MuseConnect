"""Browser sign-in lifecycle; use synthetic identities, never installed browser profiles."""

from __future__ import annotations

import asyncio
import time
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, WebSocketDisconnect
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect.main import build_runtime
from muse_connect.web import browser_login, login_display, login_window
from muse_connect.web.login_window import LoginWindow, login_proxy
from tests.test_accounts import HEADERS, select
from tests.test_muse import Wire
from tests.test_router import isolated_settings

ROOT = "/api/browser-login"
LOCAL = "http://localhost"
ADMIN = {**HEADERS, "Origin": LOCAL}


def start(client, target=None, *, automatic=False):
    reply = client.post(ROOT + "/start", json={"target": target, "automatic": automatic})
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    return {"X-Muse-Login": reply.json()["ticket"]}


def wait_for(client, ticket, phase):
    for _ in range(140):
        response = client.post(ROOT + "/status", headers=ticket)
        assert response.status_code == 200
        assert "private" not in response.text
        data = response.json()
        if data["phase"] == phase:
            return data
        assert data["phase"] not in ("failed", "cancelled"), data
        time.sleep(0.012)
    pytest.fail(f"Last state: {data}")


def preview(client, ticket, phase="ready"):
    wait_for(client, ticket, "waiting")
    result = client.post(ROOT + "/verify", headers=ticket)
    assert result.status_code == 200
    return wait_for(client, ticket, phase)


def confirm(client, ticket):
    result = client.post(ROOT + "/confirm", headers=ticket, json={"label": "工作"})
    assert "private" not in result.text and "hatch_sess" not in result.text
    return result


def test_mock_flow_requires_same_origin_admin_and_single_use_ticket(tmp_path):
    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test"))
    with TestClient(app, base_url=LOCAL) as client:
        assert client.get(ROOT).status_code == 401
        assert client.post(ROOT + "/start", json={"target": None}).status_code == 401
        client.headers.update(ADMIN)
        assert (
            client.post(
                ROOT + "/start",
                headers={"Origin": "https://elsewhere.example"},
                json={"target": None},
            ).status_code
            == 403
        )
        assert client.post(ROOT + "/start", json={}).status_code == 400
        assert client.post(ROOT + "/start", json={"target": "removed"}).status_code == 404
        ticket = start(client)
        assert client.post(ROOT + "/start", json={"target": None}).status_code == 409
        assert client.post(ROOT + "/status").status_code == 404
        assert client.post(ROOT + "/cancel", headers={"X-Muse-Login": "wrong"}).status_code == 404
        assert confirm(client, ticket).status_code == 409
        identity = preview(client, ticket)
        assert len(client.get("/api/accounts").json()["accounts"]) == 1
        saved = confirm(client, ticket).json()
        assert saved["accounts"][-1]["vm_id"] == identity["vm_id"]
        assert confirm(client, ticket).status_code in (404, 409)
        assert (
            client.post(
                "/api/chats", headers=select(saved["id"]), json={"title": "新对话"}
            ).status_code
            == 200
        )
        assert "新对话" not in client.get("/api/chats").text
        ticket = start(client, saved["id"])
        assert preview(client, ticket)["identity"] == identity["identity"]
        assert confirm(client, ticket).json()["id"] == saved["id"]
        assert "新对话" in client.get("/api/chats", headers=select(saved["id"])).text
        ticket = start(client, "default")
        assert preview(client, ticket)["vm_id"] == "vm-mock-01"
        assert confirm(client, ticket).json()["id"] == "default"


class FakeWindow:
    login = "hatch_sess=private-a"
    opened = 0
    closed = 0
    blocked = None

    def __init__(self, mode, proxy):
        self.mode = mode

    def open(self):
        type(self).opened += 1

    def is_open(self):
        return True

    def authorize(self):
        if self.blocked:
            self.blocked.wait(3)
        if self.login == "crash":
            raise RuntimeError("private-browser-url")
        return self.login

    def close(self):
        type(self).closed += 1


@pytest.fixture
def browser(tmp_path, monkeypatch, request):
    cfg = isolated_settings(
        tmp_path, ADMIN_TOKEN="local-test", MUSE_CONNECT_MOCK=False, MUSE_WATCH_INTERVAL_SEC=60
    )

    def connect(cookies, vm_id=None):
        if "invalid" in cookies:
            raise sdk.AuthError("auth/check -> 401 private")
        wire = Wire()
        wire.vm_id = connect.override or ("vm-a" if "private-a" in cookies else "vm-b")
        wire.responses.update(
            {
                "identity": {"email": wire.vm_id + "@example.org"},
                "egress.approvals": {"pending_approvals": []},
            }
        )
        return wire

    connect.override = ""
    monkeypatch.setattr(sdk, "Gateway", connect)

    class Driver(FakeWindow):
        pass

    mode = getattr(request, "param", "chrome")
    if mode == "auto":
        monkeypatch.delenv("MUSE_BROWSER_LOGIN", raising=False)
        monkeypatch.setattr(login_window, "sys", Mock(platform="win32"))
        monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
        (tmp_path / "Google/Chrome/Application").mkdir(parents=True)
        (tmp_path / "Google/Chrome/Application/chrome.exe").touch()
    else:
        monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "CHECK_INTERVAL", 0.02)
    monkeypatch.setattr(browser_login, "LoginWindow", Driver)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: True)
    app = build_runtime(cfg)
    with TestClient(app, base_url=LOCAL, headers=ADMIN, client=("127.0.0.1", 9000)) as client:
        yield cfg, client, Driver, connect
    assert Driver.opened == Driver.closed


def test_isolated_browser_cancel_invalid_login_and_cross_identity_do_not_overwrite(browser):
    cfg, client, driver, connect = browser
    assert client.get(ROOT).json()["mode"] == "chrome"
    ticket = start(client, "default")
    assert preview(client, ticket)["identity"] == "vm-a@example.org"
    assert not cfg.cookies_file.exists()
    assert client.post(ROOT + "/cancel", headers=ticket).status_code == 200
    assert not cfg.cookies_file.exists()
    ticket = start(client, "default")
    preview(client, ticket)
    assert confirm(client, ticket).status_code == 200
    previous = cfg.cookies_file.read_bytes()
    for value in ("hatch_sess=private-b", "hatch_sess=invalid", "crash"):
        driver.login = value
        ticket = start(client, "default")
        assert preview(client, ticket, "failed")["error"]
        assert cfg.cookies_file.read_bytes() == previous
        assert client.get("/api/status").json()["gateway"]["vm_id"] == "vm-a"
    driver.login = "hatch_sess=private-a"
    assert "已添加" in preview(client, start(client), "failed")["error"]
    driver.login = "hatch_sess=private-b"
    ticket = start(client)
    assert preview(client, ticket)["vm_id"] == "vm-b"
    connect.override = "vm-new"
    assert confirm(client, ticket).status_code == 409
    assert len(client.get("/api/accounts").json()["accounts"]) == 1
    connect.override = ""
    ticket = start(client)
    preview(client, ticket)
    key = confirm(client, ticket).json()["id"]
    driver.login = "hatch_sess=private-a"
    assert "身份" in preview(client, start(client, key), "failed")["error"]
    assert client.get("/api/status", headers=select(key)).json()["gateway"]["vm_id"] == "vm-b"
    for url in ("/api/accounts", "/api/activities", "/api/activities/export"):
        reply = client.get(url)
        assert "private" not in reply.text and ticket["X-Muse-Login"] not in reply.text


@pytest.mark.parametrize("browser", ["auto"], indirect=True)
def test_default_desktop_detects_login_and_requires_confirmation(browser):
    cfg, client, driver, _ = browser
    assert client.get(ROOT).json() == {"mode": "chrome", "error": ""}
    driver.login = None
    ticket = start(client, "default", automatic=True)
    wait_for(client, ticket, "waiting")
    assert confirm(client, ticket).status_code == 409
    driver.login = "hatch_sess=private-a"
    assert wait_for(client, ticket, "ready")["vm_id"] == "vm-a"
    assert driver.closed == 1 and not cfg.cookies_file.exists()
    assert confirm(client, ticket).is_success
    driver.login = "hatch_sess=private-b"
    ticket = start(client, automatic=True)
    assert wait_for(client, ticket, "ready")["vm_id"] == "vm-b"
    assert len(client.get("/api/accounts").json()["accounts"]) == 1
    saved = confirm(client, ticket).json()
    assert saved["accounts"][1]["vm_id"] == "vm-b"
    ticket = start(client, saved["id"], automatic=True)
    wait_for(client, ticket, "ready")
    assert confirm(client, ticket).json()["id"] == saved["id"]
    assert len(client.get("/api/accounts").json()["accounts"]) == 2


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_embedded_screen_only_follows_its_login_and_closes_on_success(browser, monkeypatch):
    cfg, client, driver, _ = browser
    driver.login = None
    path = ROOT + "/screen"
    address = "ws://localhost" + path
    calls = []

    async def connect(host, port):
        calls.append((host, port))
        reader = asyncio.StreamReader()
        reader.feed_data(b"synthetic display")
        writer = Mock()
        writer.write.side_effect = reader.feed_data
        writer.wait_closed = writer.drain = AsyncMock()
        return reader, writer

    monkeypatch.setattr(login_display, "open_connection", connect)
    assert client.get(ROOT).json()["mode"] == "embedded"
    assert client.get(ROOT, headers={"Host": "remote.example"}).json()["mode"] == "off"
    assert client.get("https://remote.example" + ROOT).json()["mode"] == "embedded"
    ticket = start(client, automatic=True)
    wait_for(client, ticket, "waiting")
    assert client.post(path).status_code == 404
    assert client.post(path, headers={**ticket, "Authorization": "Bearer bad"}).status_code == 401
    assert (
        client.post(
            "https://remote.example" + path, headers={**ticket, "Origin": "https://remote.example"}
        ).status_code
        == 404
    )
    response = client.post(path, headers=ticket)
    assert response.headers["cache-control"] == "no-store"
    grant = response.json()["grant"]
    assert grant != ticket["X-Muse-Login"]
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(address, headers={"Origin": "https://other.example"}),
    ):
        pytest.fail("foreign viewer accepted")
    with client.websocket_connect(address) as ws:
        ws.send_text(ticket["X-Muse-Login"])
        assert ws.receive()["code"] == 1008
    assert not calls
    with client.websocket_connect(address) as ws:
        ws.send_text(grant)
        assert ws.receive_bytes() == b"synthetic display"
        assert client.post(path, headers=ticket).status_code == 409
        with client.websocket_connect(address) as second:
            second.send_text(grant)
            assert second.receive()["code"] == 1008
        ws.send_bytes(b"test")
        assert ws.receive_bytes() == b"test"
        driver.login = "hatch_sess=private-a"
        wait_for(client, ticket, "ready")
        assert ws.receive()["code"] == 1000
    assert calls == [("muse-browser", 5900)]
    assert client.post(path, headers=ticket).status_code == 409
    assert client.post(ROOT + "/cancel", headers=ticket).is_success
    assert not cfg.cookies_file.exists()
    assert len(client.get("/api/accounts").json()["accounts"]) == 1


def test_display_grant_expires_and_is_revoked_on_cancel(monkeypatch):
    display = login_display.LoginDisplay()
    now = 100
    monkeypatch.setattr(login_display, "monotonic", lambda: now)
    grant = display.issue()
    now += 11
    assert not display._claim(grant)
    fresh = display.issue()
    display.stop()
    assert not display._claim(fresh)


@pytest.mark.parametrize("browser", ["embedded"], indirect=True)
def test_cancel_embedded_login_invalidates_viewer_and_pending_grant(browser):
    cfg, client, driver, _ = browser
    driver.login = None
    ticket = start(client, "default", automatic=True)
    wait_for(client, ticket, "waiting")
    path = ROOT + "/screen"
    assert client.post(path, headers=ticket).is_success
    assert client.post(ROOT + "/cancel", headers=ticket).is_success
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("ws://localhost" + path):
        pytest.fail("cancelled login is still accessible")
    assert client.post(path, headers=ticket).status_code == 409
    assert not cfg.cookies_file.exists()


def test_missing_session_retry_and_timeout_clear_browser(browser, monkeypatch):
    cfg, client, driver, _ = browser
    now = 100
    monkeypatch.setattr(browser_login, "monotonic", lambda: now)
    driver.login = None
    ticket = start(client)
    assert preview(client, ticket, "waiting")["error"]
    driver.login = "hatch_sess=private-a"
    preview(client, ticket)
    now += browser_login.LOGIN_SECONDS + 1
    assert confirm(client, ticket).status_code == 410
    assert not cfg.cookies_file.exists()
    assert len(client.get("/api/accounts").json()["accounts"]) == 1


def test_cancel_during_verification_never_binds(browser):
    cfg, client, driver, _ = browser
    driver.blocked = Event()
    ticket = start(client, "default")
    wait_for(client, ticket, "waiting")
    assert client.post(ROOT + "/verify", headers=ticket).status_code == 200
    try:
        assert client.post(ROOT + "/cancel", headers=ticket).status_code == 200
    finally:
        driver.blocked.set()
    assert confirm(client, ticket).status_code == 409
    assert not cfg.cookies_file.exists()


def test_real_mode_rejects_remote_console_and_keeps_manual_login(browser):
    _, client, _, _ = browser
    remote = {"Host": "remote.example", "Origin": "http://remote.example"}
    assert client.get(ROOT, headers=remote).json()["mode"] == "off"
    assert client.post(ROOT + "/start", headers=remote, json={"target": None}).status_code == 503
    assert client.post("/api/accounts", json={"cookie": "private-b"}).status_code == 200


def test_idle_browser_expires_without_a_connected_tab(browser, monkeypatch):
    cfg, client, driver, _ = browser
    monkeypatch.setattr(browser_login, "LOGIN_SECONDS", 0.12)
    ticket = start(client, "default")
    for _ in range(100):
        if driver.closed:
            break
        time.sleep(0.01)
    assert driver.closed == 1
    assert client.post(ROOT + "/verify", headers=ticket).status_code == 410
    assert not cfg.cookies_file.exists()


def test_proxy_only_and_credentialed_proxies_do_not_fall_back_to_direct(tmp_path):
    from muse_connect.proxy import ProxyManager

    for proxy in ("", "http://user:private@localhost:8118"):
        settings = isolated_settings(
            tmp_path, MUSE_CONNECT_MOCK=False, PROXY_ONLY=True, MUSE_PROXY=proxy
        )
        with pytest.raises(HTTPException) as error:
            login_proxy(ProxyManager(settings))
        assert error.value.status_code == 409
        assert "private" not in error.value.detail


@pytest.mark.parametrize(
    "mode,installed", [("off", True), ("docker", True), ("embedded", True), ("chrome", False)]
)
def test_unavailable_login_preserves_the_legacy_console(tmp_path, monkeypatch, mode, installed):
    cfg = isolated_settings(tmp_path, MUSE_CONNECT_MOCK=False, ADMIN_TOKEN="")
    monkeypatch.setenv("MUSE_BROWSER_LOGIN", mode)
    monkeypatch.setattr(browser_login, "find_spec", lambda _: installed)
    with TestClient(
        build_runtime(cfg), base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 7000)
    ) as client:
        assert client.get(ROOT).json()["mode"] == "off"
        assert client.post(ROOT + "/start", json={"target": None}).status_code == 503
        assert client.get("/api/accounts").status_code == 200


def test_desktop_driver_setup_uses_same_http_proxy_as_login(monkeypatch):
    from selenium import webdriver
    from selenium.webdriver.common.selenium_manager import SeleniumManager

    proxy = "http://127.0.0.1:8118"
    paths = Mock(return_value={"browser_path": "browser", "driver_path": "driver"})
    chrome = Mock()
    monkeypatch.setattr(login_window.shutil, "which", lambda _: None)
    monkeypatch.setattr(SeleniumManager, "binary_paths", paths)
    monkeypatch.setattr(webdriver, "Chrome", chrome)
    window = LoginWindow("chrome", proxy)
    window.open()
    args = paths.call_args.args[0]
    assert args[args.index("--proxy") + 1] == proxy
    assert f"--proxy-server={proxy}" in chrome.call_args.kwargs["options"].arguments
    chrome.return_value.get.assert_called_once_with("https://muse.ai/")
    window.close()
    with pytest.raises(HTTPException):
        LoginWindow("chrome", "socks5://127.0.0.1:1080").open()
    paths.assert_called_once()


def test_login_window_only_uses_dedicated_muse_site():
    window = LoginWindow("chrome", None)
    driver = window.driver = Mock()
    driver.current_url = "https://muse.ai.example/"
    assert window.authorize() is None
    driver.get_cookie.assert_not_called()
    driver.current_url = "https://muse.ai/"
    driver.get_cookie.return_value = {"domain": ".muse.ai", "value": "synthetic"}
    assert window.authorize() == "hatch_sess=synthetic"
    driver.get_cookie.assert_called_once_with("hatch_sess")
    window.close()
    driver.quit.assert_called_once()
