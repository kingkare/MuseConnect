"""Account assignment must select the actual transport, not only the UI label."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect.main import build_runtime
from muse_connect.models import ChannelType, InboundMessage
from muse_connect.muse.quota import QuotaAuthError, QuotaError, decode_quota
from tests.test_accounts import HEADERS, login, select
from tests.test_muse import Wire
from tests.test_router import isolated_settings
from tests.test_yolo_mode import _FakeAdapter

URL = "/api/account-routing"
API = "/v1/chat/completions"
A, B = "fixture-key-a", "fixture-key-b"


@pytest.fixture
def app(tmp_path):
    return build_runtime(
        isolated_settings(
            tmp_path,
            ADMIN_TOKEN="local-test",
            API_KEYS=f"{A},{B}",
            MUSE_WATCH_INTERVAL_SEC=60,
            TELEGRAM_ALLOWED_USERS="20",
            QQ_ALLOWED_USERS="10",
            PROACTIVE_PUSH_TARGETS="qq,telegram",
            PROACTIVE_PUSH_ENABLED=True,
        )
    )


def rules(c):
    return c.get(URL, headers=HEADERS).json()


def save(c, **patch):
    res = c.put(URL, headers=HEADERS, json={"revision": rules(c)["revision"], **patch})
    assert res.status_code == 200, res.text
    return res.json()


def history(c, key="default"):
    return c.get("/api/chats/messages", headers=select(key)).text


def turn(c, key, text, **kwargs):
    return c.post(
        API,
        headers={"Authorization": "Bearer " + key, "X-Muse-Account": "wrong"},
        json={"model": "muse-main", "messages": [{"role": "user", "content": text}], **kwargs},
    )


def test_key_owner_selects_vm_files_and_sessions_across_rotation(app):
    with TestClient(app) as c:
        key = login(c)
        initial = rules(c)
        assert initial["service"] == "default" and len(initial["keys"]) == 2
        assert A not in str(initial) and B not in str(initial)
        assert c.get(URL).status_code == 401
        assert (
            c.put(
                URL,
                headers=HEADERS,
                json={"revision": initial["revision"], "channels": {"web": key}},
            ).status_code
            == 400
        )
        assert (
            c.put(
                URL, headers=HEADERS, json={"revision": initial["revision"], "service": "missing"}
            ).status_code
            == 400
        )
        slot = initial["keys"][0]["id"]
        save(c, keys={slot: key})
        assert (
            c.put(
                URL, headers=HEADERS, json={"revision": initial["revision"], "service": key}
            ).status_code
            == 409
        )
        assert turn(c, A, "to-login-b", stream=True).status_code == 200
        assert turn(c, B, "to-primary").status_code == 200
        assert "to-login-b" in history(c, key) and "to-login-b" not in history(c)
        assert "to-primary" in history(c) and "to-primary" not in history(c, key)
        assert c.post(f"/api/accounts/{key}/remove", headers=HEADERS).status_code == 409
        api_headers = {"X-API-Key": A}
        conv = c.post("/v1/conversations", headers=api_headers, json={"mode": "side"})
        assert conv.status_code in (200, 201), conv.text
        cid = conv.json()["id"]
        side = c.get("/api/compat/status", headers=select(key)).json()["sessions"]
        main = c.get("/api/compat/status", headers=HEADERS).json()["sessions"]
        assert any(s["mode"] == "side" for s in side)
        assert [s["mode"] for s in main] == ["main"]
        upload = c.post(
            "/v1/files",
            headers=api_headers,
            files={"file": ("fixture.txt", b"one login only", "text/plain")},
        )
        assert upload.status_code in (200, 201), upload.text
        fid = upload.json()["id"]
        assert c.get("/v1/files/" + fid, headers=api_headers).is_success
        old = rules(c)
        res = c.put("/api/settings", headers=HEADERS, json={"api": {"keys": f"{B},{A}"}})
        assert res.is_success, res.text
        assert rules(c)["keys"][1]["account"] == key
        assert (
            c.put(
                URL, headers=HEADERS, json={"revision": old["revision"], "keys": {slot: None}}
            ).status_code
            == 409
        )
        save(c, keys={rules(c)["keys"][1]["id"]: None})
        assert c.get("/v1/conversations/" + cid, headers=api_headers).status_code == 404
        assert c.get("/v1/files/" + fid, headers=api_headers).status_code == 404
        save(c, service=key)
        assert c.get("/v1/conversations/" + cid, headers=api_headers).is_success
        assert c.get("/v1/files/" + fid, headers=api_headers).is_success
        assert turn(c, B, "inherited").is_success
        assert "inherited" in history(c, key) and "inherited" not in history(c)
        assert c.get("/api/accounts", headers=HEADERS).json()["accounts"][1]["is_service"]


def test_key_replacement_and_settings_reload_do_not_inherit_a_profile(app):
    with TestClient(app) as c:
        key = login(c)
        save(c, keys={rules(c)["keys"][0]["id"]: key})
        ctx = app.state.accounts._open[key].context
        assert (
            c.post(
                f"/api/accounts/{key}/yolo", headers=HEADERS, json={"enabled": "false"}
            ).status_code
            == 400
        )
        assert c.post(
            "/api/accounts/default/yolo", headers=HEADERS, json={"enabled": True}
        ).is_success
        res = c.put(
            "/api/settings",
            headers=HEADERS,
            json={"api": {"keys": f"fixture-new,{B}"}, "muse": {"reply_timeout_sec": 78}},
        )
        assert res.is_success, res.text
        assert ctx.settings is ctx.muse.settings
        assert ctx.muse.settings.muse_reply_timeout_sec == 78
        assert not ctx.settings.muse_yolo_mode and app.state.context.settings.muse_yolo_mode
        assert all(row["account"] is None for row in rules(c)["keys"])
        assert turn(c, A, "revoked").status_code == 401
        assert turn(c, "fixture-new", "new-default").is_success
        assert "new-default" in history(c) and "new-default" not in history(c, key)
        assert c.put(
            "/api/settings", headers=HEADERS, json={"api": {"keys": f"{B},{A}"}}
        ).is_success
        assert rules(c)["keys"][1]["account"] is None
        assert c.post(f"/api/accounts/{key}/remove", headers=HEADERS).is_success


def test_im_assignment_routes_messages_notifications_approvals_and_yolo(app):
    with TestClient(app) as c:
        key = login(c)
        primary = app.state.context
        profile = app.state.accounts._open[key].context
        qq, tg = _FakeAdapter(ChannelType.QQ), _FakeAdapter(ChannelType.TELEGRAM)
        for adapter in (qq, tg):
            adapter.set_inbound_handler(primary.router.handle_inbound)
            primary.channels.register(adapter)

        def emit(adapter, uid, text):
            c.portal.call(
                adapter.emit_inbound,
                InboundMessage(channel=adapter.channel_type, chat_id=uid, user_id=uid, text=text),
            )

        save(c, channels={"telegram": key})
        emit(tg, "20", "telegram-only")
        emit(qq, "10", "qq-only")
        assert "telegram-only" in history(c, key) and "telegram-only" not in history(c)
        assert "qq-only" in history(c) and "qq-only" not in history(c, key)
        for adapter in (qq, tg):
            adapter.sent.clear()
        primary.muse.enqueue_proactive_message("only-qq")
        profile.muse.enqueue_proactive_message("only-telegram")
        poll = c.post("/api/push/poll-now", headers=HEADERS).json()
        assert poll["ok"] and poll["watched_sessions"] == 2
        assert c.get("/api/push/config", headers=HEADERS).json()["watcher"]["watched_sessions"] == 2
        assert any("only-telegram" in m.text for m in tg.sent)
        assert all("only-qq" not in m.text for m in tg.sent)
        assert any("only-qq" in m.text for m in qq.sent)
        assert all("only-telegram" not in m.text for m in qq.sent)
        p = primary.muse.enqueue_approval("approval A", "")
        u = profile.muse.enqueue_approval("approval B", "")
        c.portal.call(profile.watcher.poll_once)
        c.portal.call(primary.watcher.poll_once)
        assert {item.approval_id for _, item in tg.approvals} == {u.approval_id}
        assert {item.approval_id for _, item in qq.approvals} == {p.approval_id}
        emit(tg, "20", "/yolo on")
        c.portal.call(profile.watcher.poll_once)
        assert c.get("/api/status", headers=select(key)).json()["yolo_mode"]
        assert not primary.settings.muse_yolo_mode
        assert len(c.get("/api/approvals", headers=HEADERS).json()["approvals"]) == 1
        assert not c.get("/api/approvals", headers=select(key)).json()["approvals"]
        assert c.post(
            f"/api/accounts/{key}/yolo", headers=HEADERS, json={"enabled": False}
        ).is_success
        assert not profile.settings.muse_yolo_mode
        save(c, channels={"telegram": None}, service=key)
        emit(qq, "10", "follows-default")
        assert "follows-default" in history(c, key)
        assert "follows-default" not in history(c)
        save(c, service="default")
        assert not profile.watcher._task


def test_acp_thread_keeps_owner_when_service_changes(app):
    with TestClient(app) as c:
        key = login(c)
        save(c, service=key)
        reply = c.post("/api/acp/sessions", headers=HEADERS, json={"title": "Owned by B"})
        assert reply.is_success, reply.text
        sid = reply.json()["session"]["session_id"]
        assert sid in c.get("/api/chats", headers=select(key)).text
        save(c, service="default")
        threads = c.get("/api/acp/status", headers=HEADERS).json()["active_remote_threads"]
        assert threads[0]["account_id"] == key
        assert c.post(f"/api/accounts/{key}/remove", headers=HEADERS).status_code == 409
        path = "/api/acp/sessions/" + sid
        res = c.post(path + "/prompt", headers=HEADERS, json={"text": "continue after switch"})
        assert res.is_success, res.text
        assert (
            "continue after switch"
            in c.get("/api/chats/messages", headers=select(key), params={"session_id": sid}).text
        )
        assert c.delete(path, headers=HEADERS).is_success
        assert c.post(f"/api/accounts/{key}/remove", headers=HEADERS).is_success


def test_persisted_routes_yolo_history_and_expiration(tmp_path, monkeypatch):
    cfg = isolated_settings(
        tmp_path,
        ADMIN_TOKEN="local-test",
        MUSE_CONNECT_MOCK=False,
        API_KEYS=f"{A},{B}",
        MUSE_WATCH_INTERVAL_SEC=60,
    )
    expired = False

    def connect(cookies, vm_id=None):
        if expired and "user-b" in cookies:
            raise sdk.AuthError("auth/check -> 401")
        wire = Wire()
        wire.vm_id = "profile" if "user-b" in cookies else "initial"
        wire.responses.update(
            {"egress.approvals": {"pending_approvals": []}, "identity": {"name": wire.vm_id}}
        )
        return wire

    monkeypatch.setattr(sdk, "Gateway", connect)
    quota = AsyncMock(
        side_effect=[
            decode_quota({"usage": {"percent_used": 0}}),
            decode_quota({"usage": {"percent_used": 100}}),
            QuotaError("network"),
            QuotaAuthError("expired"),
        ]
    )
    monkeypatch.setattr("muse_connect.web.accounts.fetch_quota", quota)
    with TestClient(build_runtime(cfg)) as c:
        key = login(c)
        path = f"/api/accounts/{key}/"
        assert c.post(path + "yolo", headers=HEADERS, json={"enabled": True}).is_success
        save(c, service=key, channels={"discord": key}, keys={rules(c)["keys"][0]["id"]: key})
        for idx in range(4):
            row = c.post(path + "quota", headers=HEADERS).json()["accounts"][1]
            assert row["expired"] == (idx == 3)
        assert [x["remaining_percent"] for x in row["quota_history"]] == [100, 0]
        assert row["quota"]["remaining_percent"] == 0
        assert turn(c, A, "after-expiry").status_code == 503
        assert (
            c.post("/api/acp/sessions", headers=HEADERS, json={"title": "block"}).status_code == 503
        )
        ctx = c.app.state.context
        tg = _FakeAdapter(ChannelType.TELEGRAM)
        ctx.channels.register(tg)
        assigned = c.app.state.accounts._open[key].context
        assigned.router.handle_inbound = AsyncMock()
        c.portal.call(
            ctx.router.handle_inbound,
            InboundMessage(
                channel=ChannelType.TELEGRAM, chat_id="20", user_id="20", text="expired"
            ),
        )
        assigned.router.handle_inbound.assert_not_awaited()
        assert any("检查账号登录" in m.text for m in tg.sent)
    expired = True
    app2 = build_runtime(cfg)
    with TestClient(app2) as c:
        data = rules(c)
        assert data["service"] == data["channels"]["discord"] == data["keys"][0]["account"] == key
        row = c.get("/api/accounts", headers=HEADERS).json()["accounts"][1]
        assert row["expired"] and row["yolo_mode"] and not row["connected"]
        assert len(row["quota_history"]) == 2
        primary = app2.state.context
        primary.router.send_from_web = AsyncMock()
        assert not turn(c, A, "blocked").is_success
        primary.router.send_from_web.assert_not_awaited()
        expired = False
        assert c.post(path + "login", headers=HEADERS, json={"cookie": "user-b-new"}).is_success
        row = c.get("/api/accounts", headers=HEADERS).json()["accounts"][1]
        assert row["connected"] and not row["expired"] and row["yolo_mode"]
        assert len(row["quota_history"]) == 2
