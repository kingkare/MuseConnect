"""Support exports, gateway timeouts and recovery in the live watcher path."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from muse_cli import gateway as sdk

from muse_connect.main import build_runtime
from muse_connect.models import ActivityEvent
from muse_connect.muse.approvals import ApprovalReadError
from muse_connect.muse.base import MuseAuthError
from muse_connect.muse.quota import QuotaError
from muse_connect.web.diagnostics import support_report
from tests.test_accounts import HEADERS, login, select
from tests.test_muse import Wire, chat_event
from tests.test_muse import settings as settings
from tests.test_muse import wire as wire
from tests.test_router import isolated_settings


def test_approval_outage_does_not_break_chat_or_prompt_under_yolo(settings, wire, monkeypatch):
    settings.muse_connect_mock = False
    settings.muse_yolo_mode = True
    settings.muse_watch_interval_sec = 60
    settings.admin_token = "local-test"
    clock = 10.0
    monkeypatch.setattr("muse_connect.muse.approvals.monotonic", lambda: clock)
    pending = [
        {
            "approval_id": f"secret-{i}",
            "status": "pending",
            "title": "private document",
            "decision_options": ["deny", "allow_once"],
            "message_revision": i,
        }
        for i in range(2)
    ]
    reads = 0
    decisions = []

    def respond(method, **kwargs):
        nonlocal reads
        if method == "egress.approvals":
            reads += 1
            if reads == 1:
                raise TimeoutError("secret-service-url")
            return {"pending_approvals": pending}
        if method == "egress.approval":
            return next(
                row for row in pending if row["approval_id"] == kwargs["path_params"]["approval_id"]
            )
        if method == "egress.approval.decide":
            decisions.append(kwargs["body"])
            return {"status": "approved"}
        return wire.respond(method, **kwargs)

    wire.call_json.side_effect = respond
    app = build_runtime(settings)
    ctx = app.state.context
    with TestClient(app, headers=HEADERS) as client:
        assert reads == 1
        status = client.get("/api/status").json()
        assert status["gateway"]["authenticated"] and status["gateway"]["last_error"] is None
        assert status["pending_approvals_count"] is None
        result = client.get("/api/approvals")
        assert result.status_code == 504 and result.headers["retry-after"] == "2"
        assert "secret" not in result.text and "自动重试" in result.text
        wire.histories[None] = [chat_event(1, text="private message")]
        client.portal.call(ctx.watcher.poll_once)
        assert ctx.watcher.main_last_seq == 1 and not ctx.watcher.last_error
        assert not ctx.watcher._failures and reads == 1 and decisions == []
        first = client.get("/api/activities/export").json()
        assert first["runtime"]["approval_read_failures"] == 1
        assert first["runtime"]["yolo"] and first["runtime"]["connected"]
        assert first["events"][0]["code"] == "APPROVAL_READ_TIMEOUT"
        assert first["events"][0]["timeout_sec"] == 5
        clock += 3
        client.portal.call(ctx.watcher.poll_once)
        client.portal.call(ctx.watcher.poll_once)
        assert [(d["decision"], d["expected_message_revision"]) for d in decisions] == [
            ("allow_once", 0),
            ("allow_once", 1),
        ]
        report = client.get("/api/activities/export")
        assert "private" not in report.text and "secret" not in report.text
        data = report.json()
        assert data["runtime"]["approval_read_failures"] == 0
        assert client.get("/api/status").json()["pending_approvals_count"] == 0
        assert data["runtime"]["last_approval_read_at"]
        codes = [row.get("code") for row in data["events"]]
        assert codes.count("APPROVAL_READ_RECOVERED") == 1
        assert codes.count("YOLO_APPROVED") == 2
        assert all(row["title"] != "Muse 请求审批" for row in data["events"])


async def test_concurrent_list_requests_share_one_read_and_never_act_on_stale_rows(tmp_path):
    ctx = build_runtime(isolated_settings(tmp_path, MUSE_YOLO_MODE=True)).state.context
    await ctx.store.initialize()
    approval = ctx.muse.enqueue_approval("title", "detail")
    start, finish = asyncio.Event(), asyncio.Event()

    async def read():
        start.set()
        await finish.wait()
        return [approval]

    ctx.muse.list_pending_approvals = AsyncMock(side_effect=read)
    try:
        first = asyncio.create_task(ctx.watcher.read_approvals())
        await start.wait()
        second = asyncio.create_task(ctx.watcher.read_approvals())
        await asyncio.sleep(0)
        finish.set()
        assert await asyncio.gather(first, second) == [[approval], [approval]]
        ctx.muse.list_pending_approvals.assert_awaited_once()
        ctx.muse.decide_approval = AsyncMock()
        ctx.muse.list_pending_approvals.side_effect = TimeoutError("private")
        await ctx.watcher.poll_once()
        ctx.muse.decide_approval.assert_not_awaited()
        ctx.watcher.wake()
        ctx.muse.list_pending_approvals.side_effect = MuseAuthError("expired")
        with pytest.raises(MuseAuthError):
            await ctx.watcher.read_approvals()
    finally:
        await ctx.store.close()


@pytest.mark.parametrize("status", [401, 404, 503])
async def test_sentinel_unavailable_retries_and_preserves_login(settings, wire, status):
    settings.muse_connect_mock = False
    ctx = build_runtime(settings).state.context
    await ctx.store.initialize()
    try:
        await ctx.muse.connect()

        def respond(method, **kwargs):
            if method == "chat.unread_count":
                return {"unread": 0}
            raise sdk.GatewayError(status, "internal-secret")

        wire.call_json.side_effect = respond
        with pytest.raises(ApprovalReadError):
            await ctx.watcher.read_approvals()
        [event] = await ctx.store.list_activities()
        assert event.metadata["status_code"] == status and "secret" not in str(event)
        assert (await ctx.muse.get_status()).authenticated
    finally:
        await ctx.muse.close()
        await ctx.store.close()


async def test_decision_timeout_rechecks_the_list_and_preserves_actual_results(settings, wire):
    settings.muse_connect_mock = False
    settings.muse_yolo_mode = True
    ctx = build_runtime(settings).state.context
    await ctx.store.initialize()
    pending = [
        {"approval_id": key, "decision_options": ["deny", "allow_once"], "message_revision": 2}
        for key in ("timeout", "expired", "denied", "unknown", "approved")
    ]
    submitted = []

    def respond(method, **kwargs):
        if method == "egress.approvals":
            return {"pending_approvals": pending}
        if method == "egress.approval":
            return next(
                a for a in pending if a["approval_id"] == kwargs["path_params"]["approval_id"]
            )
        if method == "egress.approval.decide":
            body = kwargs["body"]
            submitted.append(body["approval_id"])
            if body["approval_id"] == "timeout":
                raise TimeoutError("secret")
            return {"status": body["approval_id"]}
        return wire.respond(method, **kwargs)

    wire.call_json.side_effect = respond
    try:
        await ctx.watcher.poll_once()
        assert ctx.watcher.approvals.count == 2
        assert not ctx.watcher.last_error and not (await ctx.muse.get_status()).last_error
        pending.clear()  # The first write may already have succeeded at Muse.
        ctx.router._yolo_retries.clear()
        await ctx.watcher.poll_once()
        assert submitted == ["timeout", "expired", "denied", "unknown", "approved"]
        assert ctx.watcher.approvals.count == 0
        rows = await ctx.store.list_activities()
        assert [row.metadata["code"] for row in rows if "code" in row.metadata] == [
            "YOLO_SUBMIT_TIMEOUT",
            "YOLO_EXPIRED",
            "YOLO_DENIED",
            "YOLO_UNCONFIRMED",
            "YOLO_APPROVED",
        ]
        assert all("secret" not in str(row) and row.title != "Muse 请求审批" for row in rows)
    finally:
        await ctx.muse.close()
        await ctx.store.close()


def test_web_gateway_error_keeps_operation_and_http_status_only(settings, wire):
    settings.muse_connect_mock = False
    settings.muse_watch_interval_sec = 60
    settings.admin_token = "local-test"
    wire.responses["egress.approvals"] = {"pending_approvals": []}
    with TestClient(build_runtime(settings), headers=HEADERS) as client:
        wire.call_json.side_effect = sdk.GatewayError(429, "private response and token")
        result = client.get("/api/chats/messages?session_id=private-chat")
        assert result.status_code == 502
        report = client.get("/api/activities/export")
        assert "private" not in report.text
        row = report.json()["events"][-1]
        assert row["code"] == "HISTORY_FAILED" and row["status_code"] == 429
        assert row["duration_ms"] >= 0


async def test_poll_errors_are_logged_once_per_episode_with_recovery(tmp_path):
    ctx = build_runtime(isolated_settings(tmp_path)).state.context
    await ctx.store.initialize()
    try:
        await ctx.muse.connect()
        await ctx.watcher.poll_once()
        poll = ctx.watcher.muse.poll_session_events
        ctx.watcher.muse.poll_session_events = AsyncMock(side_effect=TimeoutError("private"))
        await ctx.watcher.poll_once()
        await ctx.watcher.poll_once()
        ctx.watcher.muse.poll_session_events = poll
        await ctx.watcher.poll_once()
        report = await support_report(
            await ctx.store.list_activities(), None, ctx, service=True, mock=True
        )
        assert "private" not in json.dumps(report, default=str)
        assert [event["code"] for event in report["events"]] == [
            "WATCH_POLL_FAILED",
            "WATCH_POLL_RECOVERED",
        ]
        assert report["events"][0]["failure"] == "timeout"
    finally:
        await ctx.muse.close()
        await ctx.store.close()


def test_offline_profile_can_export_after_restart_without_login(tmp_path, monkeypatch):
    cfg = isolated_settings(tmp_path, ADMIN_TOKEN="local-test", MUSE_CONNECT_MOCK=False)
    monkeypatch.setattr(sdk, "Gateway", Mock(return_value=Wire()))
    monkeypatch.setattr(
        "muse_connect.web.accounts.fetch_quota", AsyncMock(side_effect=QuotaError("private"))
    )
    with TestClient(build_runtime(cfg)) as client:
        key = login(client)
        for _ in range(2):
            assert client.post(f"/api/accounts/{key}/quota", headers=HEADERS).status_code == 200
    offline = Mock(side_effect=AssertionError("Export attempted a new login"))
    monkeypatch.setattr(sdk, "Gateway", offline)
    with TestClient(build_runtime(cfg)) as client:
        rows = client.get("/api/activities", headers=select(key)).json()["activities"]
        assert [r["metadata"]["code"] for r in rows] == ["QUOTA_FAILED"]
        report = client.get("/api/activities/export", headers=select(key))
        assert report.status_code == 200 and "private" not in report.text
        assert report.json()["runtime"]["scope"] == "profile"
        assert "authenticated" not in report.json()["runtime"]
        assert report.json()["events"][0]["code"] == "QUOTA_FAILED"
        offline.assert_not_called()


def test_diagnostic_download_is_admin_only_exact_and_account_scoped(tmp_path):
    app = build_runtime(isolated_settings(tmp_path, ADMIN_TOKEN="local-test"))
    url = "/api/activities/export"
    with TestClient(app) as client:
        assert client.get(url).status_code == 401
        assert client.post(url, json={"ids": [1]}).status_code == 401
        primary = app.state.context

        async def seed():
            for level in ("warn", "success", "error"):
                await primary.store.record_activity(
                    level=level,
                    kind="approval",
                    title="Muse 请求审批",
                    detail="private text",
                    channel="web",
                    session_id="private-sid",
                    metadata={
                        "approval_id": "private-approval",
                        "duration_ms": 75,
                        "targets": [{"chat_id": "private-chat"}],
                        "url": "https://private.test",
                    },
                )

        client.portal.call(seed)
        secondary = select(login(client))
        assert client.get(url, headers=secondary).json()["count"] == 0
        assert client.get(url, headers=select("missing")).status_code == 404
        assert client.post(url, headers=secondary, json={"ids": [1]}).status_code == 409
        assert client.post(url, headers=HEADERS, json={"ids": []}).status_code == 422
        result = client.post(url, headers=HEADERS, json={"ids": [3, 1]})
        assert result.status_code == 200 and "private" not in result.text
        assert "local-test" not in result.text and "demo@muse.ai" not in result.text
        assert "attachment;" in result.headers["content-disposition"]
        assert "no-store" in result.headers["cache-control"]
        report = result.json()
        assert report["levels"] == {"warn": 1, "error": 1}
        assert [e["id"] for e in report["events"]] == [1, 3]
        assert all(
            e["approval"] == "approval-1" and e["session"] == "session-1" and e["duration_ms"] == 75
            for e in report["events"]
        )
        assert client.get(url, headers=HEADERS).json()["count"] == 3
        assert "private text" in client.get("/api/activities", headers=HEADERS).text


async def test_support_report_drops_free_text_and_untrusted_metadata():
    event = ActivityEvent(
        kind="secret-kind",
        channel="secret-account",
        title="Bearer secret-key",
        detail="secret chat",
        metadata={
            "code": "secret-code",
            "error": "secret",
            "session_id": "secret",
            "status": ["secret"],
            "duration_ms": "secret",
            "files": [{"file_id": "secret"}],
            "yolo": "secret",
        },
    )
    report = await support_report([event], None, None, service=False, mock=False)
    assert "secret" not in json.dumps(report, default=str)
    assert report["events"][0]["title"] == "其他事件"
