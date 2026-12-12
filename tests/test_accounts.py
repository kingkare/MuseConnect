"""Isolated multi-login console, quota and credential handling."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect.main import build_runtime
from muse_connect.muse import quota
from muse_connect.muse.quota import QuotaError, decode_quota
from tests.test_muse import Wire
from tests.test_router import isolated_settings

HEADERS = {"Authorization": "Bearer local-test"}


def login(client, cookie="demo-user-b", label="工作"):
    result = client.post("/api/accounts", headers=HEADERS, json={"label": label, "cookie": cookie})
    assert result.status_code == 200, result.text
    assert cookie not in result.text
    return result.json()["id"]


def select(key):
    return {**HEADERS, "X-Muse-Account": key}


def test_admin_only_and_account_isolation(tmp_path):
    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test"))
    with TestClient(app) as client:
        assert client.get("/api/accounts").status_code == 401
        assert client.post("/api/accounts", json={"cookie": "test"}).status_code == 401
        assert client.post("/api/accounts/default/quota").status_code == 401
        assert (
            client.post("/api/accounts", headers=HEADERS, json={"cookie": "invalid"}).status_code
            == 401
        )
        key = login(client)
        assert (
            client.post(
                "/api/accounts", headers=HEADERS, json={"cookie": "demo-user-b"}
            ).status_code
            == 409
        )
        other = select(key)
        result = client.get("/api/status", headers=other)
        assert result.json()["gateway"]["vm_id"] != "vm-mock-01"
        assert client.get("/api/status", headers=HEADERS).json()["gateway"]["vm_id"] == "vm-mock-01"
        assert client.get("/api/chats", headers=select("missing")).status_code == 404
        assert (
            client.post("/api/chats", headers=other, json={"title": "账号 B 会话"}).status_code
            == 200
        )
        assert "账号 B 会话" not in client.get("/api/chats", headers=HEADERS).text
        assert "账号 B 会话" in client.get("/api/chats", headers=other).text
        result = client.post("/api/chat/send", headers=other, json={"text": "画一张蓝色图片"})
        media = result.json()["reply"]["attachments"][0]["url"]
        assert client.get(media, headers=HEADERS).status_code == 404
        assert client.get(media, headers=other).status_code == 200
        assert client.get(media, params={"account": key}, headers=HEADERS).status_code == 200
        assert client.get(media, params={"account": "default"}, headers=other).status_code == 400
        upload = client.post(
            "/api/info/files/upload", headers=other, files={"files": ("private.txt", b"b")}
        )
        assert upload.status_code == 200
        assert "private.txt" in client.get("/api/info/files", headers=other).text
        assert "private.txt" not in client.get("/api/info/files", headers=HEADERS).text
        assert "蓝色图片" in client.get("/api/info/search?q=蓝色", headers=other).text
        assert "蓝色图片" not in client.get("/api/chats/messages", headers=HEADERS).text
        client.post("/api/mock/trigger", headers=other, json={"kind": "approval", "title": "审批B"})
        assert "审批B" in client.get("/api/approvals", headers=other).text
        assert "审批B" not in client.get("/api/approvals", headers=HEADERS).text
        assert "Muse 已回复" not in client.get("/api/activities", headers=HEADERS).text
        path = f"/api/accounts/{key}"
        assert client.post(path + "/verify", headers=other).status_code == 200
        res = client.post(path + "/rename", headers=other, json={"label": "改名"})
        assert res.json()["accounts"][1]["label"] == "改名"
        renewed = client.post(path + "/login", headers=other, json={"cookie": "new-session"})
        assert renewed.json()["accounts"][1]["label"] == "改名"
        assert "审批B" in client.get("/api/approvals", headers=other).text
        assert "账号 B 会话" in client.get("/api/chats", headers=other).text
        assert client.post("/api/accounts/default/remove", headers=other).status_code == 409
        assert client.post(path + "/remove", headers=other).status_code == 409
        assert client.post(path + "/remove", headers=HEADERS).status_code == 200
        assert (
            client.post("/api/chat/send", headers=other, json={"text": "stale"}).status_code == 404
        )
        assert "stale" not in client.get("/api/chats/messages", headers=HEADERS).text


@pytest.mark.parametrize("used", [0, 3.5, "16", 100, 101])
def test_quota_mapping(used):
    value = decode_quota(
        {"data": {"usage": {"percentUsed": used, "resetsAt": 1793244675000}, "topupBalance": 0}}
    )
    assert value["remaining_percent"] == max(0, 100 - float(used))
    assert value["resets_at"] == "2026-10-29T03:31:15+00:00"
    assert value["topup_balance"] == 0 and value["topup_total"] is None


@pytest.mark.parametrize("used", [None, "", -1, True, "nan", "inf"])
def test_invalid_quota_never_reports_full(used):
    with pytest.raises(QuotaError):
        decode_quota({"usage": {"percent_used": used}})


async def test_quota_respects_muse_proxy_policy(monkeypatch):
    from muse_connect.proxy import ProxyRequiredError

    send = Mock()
    monkeypatch.setattr(quota.requests, "request", send)
    proxy = Mock()
    proxy.resolve.side_effect = ProxyRequiredError("blocked")
    with pytest.raises(QuotaError, match="代理"):
        await quota.fetch_quota("hatch_sess=private", proxy)
    send.assert_not_called()
    proxy.resolve.side_effect = ["http://localhost:1234", None]
    send.side_effect = [
        Mock(status_code=200, json=lambda: {"access_token": "quota-token"}),
        Mock(
            status_code=200,
            json=lambda: {
                "usage_row_label": "Pro",
                "usage": {"percent_used": 42.5, "resets_at": "2026-12-16T10:00:00+08:00"},
                "topup_balance": "5000",
                "topup_total": 10000,
            },
        ),
    ]
    data = await quota.fetch_quota("hatch_sess=private", proxy)
    assert data["remaining_percent"] == 57.5 and data["plan"] == "Pro"
    assert data["resets_at"] == "2026-12-16T02:00:00+00:00"
    assert data["topup_balance"] == 5000 and data["topup_total"] == 10000
    assert [call.kwargs["curl_options"][quota.CurlOpt.PROXY] for call in send.call_args_list] == [
        "http://localhost:1234",
        "",
    ]


def test_persistent_login_identity_and_quota(tmp_path, monkeypatch):
    settings = isolated_settings(tmp_path, ADMIN_TOKEN="local-test", MUSE_CONNECT_MOCK=False)

    def connect(cookies, vm_id=None):
        result = Wire()
        result.vm_id = "vm-a" if "service-a" in cookies else "vm-b"
        if "new-c" in cookies:
            result.vm_id = "vm-c"
        if "rejected" in cookies:
            raise sdk.AuthError("auth/check -> 401 rejected")
        result.responses.update(
            {
                "identity": {"email": result.vm_id + "@example.org"},
                "egress.approvals": {"pending_approvals": []},
            }
        )
        return result

    monkeypatch.setattr(sdk, "Gateway", connect)
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        assert not kwargs["allow_redirects"] and kwargs["verify"]
        if method == "POST":
            assert url == "https://muse.ai/api/auth/check"
            assert kwargs["headers"]["Cookie"] == "hatch_sess=secondary-b"
            return Mock(status_code=200, json=lambda: {"access_token": "test-token"})
        assert url == "https://hatch-api.meta.ai/hatch/subscription"
        assert "Cookie" not in kwargs["headers"]
        assert kwargs["headers"]["Authorization"] == "Bearer test-token"
        return Mock(
            status_code=200,
            json=lambda: {"usage": {"percent_used": 91}, "topup_balance": 0, "extra": "secret"},
        )

    monkeypatch.setattr(quota.requests, "request", request)
    with TestClient(build_runtime(settings)) as client:
        assert (
            client.post("/api/cookie", headers=HEADERS, json={"cookie": "service-a"}).status_code
            == 200
        )
        key = login(client, "secondary-b")
        path = f"/api/accounts/{key}"
        assert (
            client.post(
                "/api/cookie", headers=HEADERS, json={"cookie": "new-c", "expected_vm": "vm-a"}
            ).status_code
            == 409
        )
        assert (
            client.post("/api/cookie", headers=HEADERS, json={"cookie": "secondary-b"}).status_code
            == 409
        )
        assert settings.cookies_file.read_text().strip() == "hatch_sess=service-a"
        assert (
            client.post("/api/accounts", headers=HEADERS, json={"cookie": "service-a"}).status_code
            == 409
        )
        assert (
            client.post(path + "/login", headers=HEADERS, json={"cookie": "service-a"}).status_code
            == 409
        )
        assert (
            client.post(path + "/login", headers=HEADERS, json={"cookie": "rejected"}).status_code
            == 401
        )
        assert client.get("/api/status", headers=select(key)).json()["gateway"]["vm_id"] == "vm-b"
        assert client.get("/api/status", headers=HEADERS).json()["gateway"]["vm_id"] == "vm-a"
        res = client.post(path + "/quota", headers=HEADERS)
        assert res.status_code == 200 and "test-token" not in res.text and "secret" not in res.text
        assert len(calls) == 2
        a, b = res.json()["accounts"]
        assert a["quota"] is None and b["quota"]["remaining_percent"] == 9
        monkeypatch.setattr(quota.requests, "request", Mock(return_value=Mock(status_code=429)))
        cached = client.post(path + "/quota", headers=HEADERS).json()["accounts"][1]
        assert cached["quota"] == b["quota"] and "频繁" in cached["quota_error"]
        assert (
            client.post(path + "/login", headers=HEADERS, json={"cookie": "renewed-b"}).status_code
            == 200
        )
        # The CLI can replace cookies.txt independently of the running gateway.
        settings.cookies_file.write_text("hatch_sess=new-c\n", encoding="utf-8")
        fetch = AsyncMock(return_value=decode_quota({"usage": {"percent_used": 60}}))
        monkeypatch.setattr("muse_connect.web.accounts.fetch_quota", fetch)
        service = client.post("/api/accounts/default/quota", headers=HEADERS).json()["accounts"][0]
        assert service["vm_id"] == "vm-a" and service["quota"]["remaining_percent"] == 40
        assert fetch.await_args.args[0] == "hatch_sess=service-a"
        assert (
            client.post("/api/cookie", headers=HEADERS, json={"cookie": "new-c"}).json()["gateway"][
                "vm_id"
            ]
            == "vm-c"
        )
        assert "secondary-b" not in client.get("/api/activities", headers=HEADERS).text
        assert client.get("/api/accounts", headers=HEADERS).json()["accounts"][0]["quota"] is None
    assert b"secondary-b" not in settings.db_path.read_bytes()
    assert b"renewed-b" not in settings.db_path.read_bytes()
    assert not (settings.data_dir / "profiles" / key / "muse-cli" / "cookies.txt").exists()
    with TestClient(build_runtime(settings)) as client:
        data = client.get("/api/accounts", headers=HEADERS).json()["accounts"][1]
        assert data["label"] == "工作" and data["quota"] == b["quota"]
        assert client.post(path + "/verify", headers=HEADERS).status_code == 200
        assert client.get("/api/status", headers=select(key)).json()["gateway"]["vm_id"] == "vm-b"
