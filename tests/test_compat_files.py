from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import timedelta
from pathlib import Path
from stat import S_IMODE
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from muse_connect.compat import engine, files
from muse_connect.compat.files import FILE_INDEX_KEY
from muse_connect.main import build_runtime
from muse_connect.models import utc_now
from muse_connect.muse.base import MuseGatewayError
from muse_connect.muse.mock import MockMuseGateway
from tests.test_compat_api import (
    _CHAT,
    _CLEANUP,
    _KEY,
    _MESSAGES,
    _RESPONSES,
    _STATUS,
    Harness,
    _body,
    _message,
)
from tests.test_compat_api import runtime as runtime
from tests.test_router import isolated_settings

_FILES = "/v1/files"
_OTHER = {"Authorization": "Bearer fixture-api-two"}


def _upload(
    client: TestClient,
    filename: str = "notes.txt",
    text: str | bytes = "file body",
    media: str = "application/octet-stream",
    **kwargs: Any,
) -> httpx.Response:
    return client.post(_FILES, files={"file": (filename, text, media)}, **kwargs)


def _path(file_id: str) -> str:
    return f"{_FILES}/{file_id}"


def _change(runtime: Harness, **patch: Any) -> None:
    response = runtime.client.put("/api/settings", json={"api": patch})
    assert response.is_success, response.text


def _tools(path: str, name: str = "lookup") -> list[dict]:
    schema = {"type": "object"}
    if path == _MESSAGES:
        return [{"name": name, "input_schema": schema}]
    if path == _RESPONSES:
        return [{"type": "function", "name": name, "parameters": schema}]
    return [{"type": "function", "function": {"name": name, "parameters": schema}}]


def test_files_crud_owner_isolation_and_storage(runtime: Harness) -> None:
    client = runtime.client
    response = _upload(
        client, r"..\private\notes.txt", b"\xef\xbb\xbfhello", data={"purpose": "assistants"}
    )
    assert response.status_code == 200, response.text
    row = response.json()
    assert re.fullmatch(r"file-[0-9a-f]{24}", row["id"])
    assert row == {
        "id": row["id"],
        "object": "file",
        "bytes": 8,
        "created_at": row["created_at"],
        "expires_at": row["created_at"] + 24 * 3600,
        "filename": "notes.txt",
        "purpose": "assistants",
        "status": "processed",
    }
    where = _path(row["id"])
    blob = runtime.context.settings.data_dir / "compat_files" / "mock" / f"{row['id']}.txt"
    assert blob.read_bytes() == b"hello"
    if os.name != "nt":
        assert S_IMODE(blob.stat().st_mode) == 0o600
    assert client.get(_FILES).json() == {"object": "list", "data": [row], "has_more": False}
    assert client.get(where).json() == row
    content = client.get(where + "/content")
    assert (
        content.headers["content-type"] == "text/plain; charset=utf-8" and content.text == "hello"
    )
    assert client.get(_STATUS).json()["files"] == {"count": 1, "bytes": 8}

    assert client.get(_FILES, headers=_OTHER).json()["data"] == []
    for attempt in (
        client.get(where, headers=_OTHER),
        client.get(where + "/content", headers=_OTHER),
        client.delete(where, headers=_OTHER),
        client.get(_FILES + "/not-a-file"),
    ):
        assert attempt.status_code == 404 and attempt.json()["error"]["code"] == "file_not_found"
    assert client.delete(where).json() == {"id": row["id"], "object": "file", "deleted": True}
    assert not blob.exists() and client.get(where).status_code == 404


@pytest.mark.parametrize(
    ("filename", "body", "media", "code"),
    [
        ("diagram.pdf", b"%PDF", "application/pdf", "unsupported_file_type"),
        ("bad.txt", b"\xff", "text/plain", "invalid_file_encoding"),
        ("bad.md", b"foo\x00bar", "text/markdown", "invalid_file_encoding"),
        ("bad.json", b"['not-json']", "application/json", "invalid_json_file"),
        ("bad.json", b"[NaN]", "application/octet-stream", "invalid_json_file"),
    ],
)
def test_file_validation(
    runtime: Harness, filename: str, body: bytes, media: str, code: str
) -> None:
    response = _upload(runtime.client, filename, body, media)
    assert response.status_code == 400 and response.json()["error"]["code"] == code
    assert response.json()["error"]["muse_action"] == "manual"
    assert runtime.client.get(_FILES).json()["data"] == []


@pytest.mark.parametrize(
    ("media", "value"), [("text/markdown", "# Notes"), ("application/json", "[]")]
)
def test_upload_recognizes_mime_without_extension(runtime: Harness, media: str, value: str) -> None:
    response = _upload(runtime.client, "notes", value, media)
    assert response.is_success, response.text
    assert response.json()["purpose"] == "user_data"
    assert _upload(runtime.client, data={"purpose": "长" * 65}).status_code == 400


@pytest.mark.parametrize("code", ["file_too_large", "file_quota_exceeded"])
def test_streaming_file_limits_reject_without_consuming_the_rest(
    runtime: Harness, code: str
) -> None:
    _change(runtime, **{"file_max_bytes" if code == "file_too_large" else "file_total_bytes": 1024})

    async def exercise() -> None:
        async def incoming():
            yield b'--bound\r\nContent-Disposition: form-data; name="file"; filename="big.txt"\r\n\r\n'
            yield b"a" * 1025
            pytest.fail("upload continued reading after reaching its size or quota limit")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runtime.client.app),
            base_url="http://testserver",
            headers={"Authorization": f"Bearer {_KEY}"},
        ) as client:
            result = await client.post(
                _FILES,
                content=incoming(),
                headers={"Content-Type": "multipart/form-data; boundary=bound"},
            )
        assert result.status_code == 413 and result.json()["error"]["code"] == code

    runtime.client.portal.call(exercise)


def test_files_use_per_key_quota_and_release_it_on_delete(runtime: Harness) -> None:
    client = runtime.client
    _change(runtime, file_max_bytes=1024, file_total_bytes=1400)
    first = _upload(client, text=b"a" * 900).json()
    over = _upload(client, text=b"b" * 501)
    assert over.status_code == 413 and over.json()["error"]["code"] == "file_quota_exceeded"
    assert _upload(client, text=b"c" * 600, headers=_OTHER).is_success
    assert client.delete(_path(first["id"])).is_success
    assert _upload(client, text=b"d" * 600).is_success


def test_expired_files_are_private_and_references_know_they_expired_after_cleanup(
    runtime: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = runtime.client
    _change(runtime, file_ttl_hours=1)
    file = _upload(client).json()
    client.get(_STATUS)
    monkeypatch.setattr(files, "utc_now", lambda: utc_now() + timedelta(hours=2))
    assert client.get(_path(file["id"])).status_code == 404
    assert client.get(_FILES).json()["data"] == []
    directory = runtime.context.settings.data_dir / "compat_files" / "mock"
    orphan = directory / f"file-{'f' * 24}.txt"
    orphan.write_text("unused", encoding="utf-8")
    assert client.post(_CLEANUP).json() == {"ok": True, "removed": 0, "files_removed": 2}
    assert list(directory.iterdir()) == []
    request = _body(muse_files={"user_prompt": file["id"]})
    expired = client.post(_CHAT, json=request)
    assert expired.status_code == 400 and expired.json()["error"]["code"] == "file_expired"
    private = client.post(_CHAT, json=request, headers=_OTHER)
    assert private.status_code == 404 and private.json()["error"]["code"] == "file_not_found"
    assert not runtime.sent


def test_startup_sweeps_orphans_and_keeps_indexed_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "muse_connect.main._build_gateway", lambda settings, **_: MockMuseGateway(settings)
    )
    settings = isolated_settings(tmp_path, ADMIN_TOKEN="fixture", MUSE_CONNECT_MOCK=False)
    headers = {"Authorization": "Bearer fixture"}
    with TestClient(build_runtime(settings), headers=headers) as client:
        row = _upload(client).json()
    orphan = settings.data_dir / "compat_files" / f"file-{'d' * 24}.txt"
    orphan.write_text("orphan", encoding="utf-8")
    with TestClient(build_runtime(isolated_settings(tmp_path)), client=("127.0.0.1", 50300)):
        assert orphan.exists()
    with TestClient(build_runtime(settings), headers=headers) as client:
        assert not orphan.exists()
        assert client.get(_path(row["id"]) + "/content").text == "file body"


def test_lazy_file_sweep_is_throttled_even_with_conversation_expiry_off(
    runtime: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 1.0
    now = utc_now()
    calls = []
    cleanup = files.CompatFiles.cleanup

    async def observed(instance: files.CompatFiles) -> int:
        removed = await cleanup(instance)
        calls.append(removed)
        return removed

    monkeypatch.setattr(engine, "monotonic", lambda: clock)
    monkeypatch.setattr(files, "utc_now", lambda: now)
    monkeypatch.setattr(files.CompatFiles, "cleanup", observed)
    _change(runtime, side_idle_hours=0, file_ttl_hours=1)
    file = _upload(runtime.client).json()

    async def wait_for(count: int) -> None:
        async with asyncio.timeout(3):
            while len(calls) < count:
                await asyncio.sleep(0.01)

    runtime.client.portal.call(wait_for, 1)
    assert calls == [0]
    now += timedelta(hours=2)
    clock += 599
    assert runtime.client.get(_path(file["id"])).status_code == 404
    assert calls == [0]
    clock += 2
    runtime.client.get("/v1/models")
    runtime.client.portal.call(wait_for, 2)
    assert calls == [0, 1]


@pytest.mark.parametrize("path", [_CHAT, _RESPONSES, _MESSAGES])
def test_native_file_refs_expand_to_text(runtime: Harness, path: str) -> None:
    client = runtime.client
    file_id = _upload(client, "schedule.md", "正文天气").json()["id"]
    if path == _CHAT:
        block = {"type": "file", "file": {"file_id": file_id}}
    elif path == _RESPONSES:
        block = {"type": "input_file", "file_id": file_id}
    else:
        block = {"type": "document", "source": {"type": "file", "file_id": file_id}}
    field = "input" if path == _RESPONSES else "messages"
    body = _body(path, **{field: [{"role": "user", "content": [block]}]})
    response = client.post(path, json=body)
    assert response.is_success, response.text
    assert runtime.sent[-1][0] == "user:\n[File: schedule.md]\n正文天气\n[/File]"
    assert client.post(path, json=body, headers=_OTHER).status_code == 404
    assert len(runtime.sent) == 1


@pytest.mark.parametrize("path", [_CHAT, _RESPONSES, _MESSAGES])
def test_muse_files_position_and_protocol_tool_merge(runtime: Harness, path: str) -> None:
    client = runtime.client
    sys_id = _upload(client, "system.txt", "prepended system").json()["id"]
    user_id = _upload(client, "user.txt", "appended prompt").json()["id"]
    ctx_id = _upload(client, "context.md", "supporting notes").json()["id"]
    tools_id = _upload(client, "tools.json", json.dumps(_tools(path))).json()["id"]
    fields: dict[str, Any] = {
        "tools": _tools(path, name="search"),
        "muse_files": {
            "system_prompt": sys_id,
            "user_prompt": user_id,
            "context": [ctx_id],
            "tools": tools_id,
        },
    }
    if path == _CHAT:
        fields["messages"] = [_message("existing system", "system"), _message("current turn")]
    elif path == _MESSAGES:
        fields.update(system="existing system", messages=[_message("current turn")])
    else:
        fields.update(instructions="existing system", input="current turn")
    response = client.post(path, json=_body(path, **fields))
    assert response.is_success, response.text
    text = runtime.sent[-1][0]
    expected = [
        "prepended system",
        "existing system",
        "JSON Schema:",
        "supporting notes",
        "current turn",
        "appended prompt",
    ]
    assert [text.index(value) for value in expected] == sorted(
        text.index(value) for value in expected
    )
    assert "- lookup:" in text and "- search:" in text
    duplicate = client.post(path, json=_body(path, **(fields | {"tools": _tools(path)})))
    assert duplicate.status_code == 400 and "工具名称须唯一" in duplicate.text


@pytest.mark.parametrize("path", [_CHAT, _RESPONSES, _MESSAGES])
def test_inline_files_with_optional_request_and_repeated_context(
    runtime: Harness, path: str
) -> None:
    first = runtime.client.post(
        path,
        files=[
            ("system_prompt", ("system.md", "system text")),
            ("context", ("one.txt", "first file")),
            ("context", ("two.txt", "second file")),
            ("tools", ("tools.json", json.dumps(_tools(path)))),
            ("user_prompt", ("user.txt", "user text")),
        ],
    )
    assert first.is_success, first.text
    assert first.json()["model"] == "muse" and "x-muse-file-ids" not in first.headers
    prompt = runtime.sent[-1][0]
    assert prompt.index("system text") < prompt.index("first file") < prompt.index("second file")
    assert prompt.index("second file") < prompt.index("user text")
    assert "JSON Schema:" in prompt and _upload_store_state(runtime) is None


def _upload_store_state(runtime: Harness) -> str | None:
    return runtime.client.portal.call(runtime.context.store.get_kv, FILE_INDEX_KEY)


def test_inline_store_returns_ids_in_form_order_and_applies_quota(runtime: Harness) -> None:
    client = runtime.client
    _change(runtime, file_total_bytes=1024)
    response = client.post(
        _CHAT,
        data={"request": json.dumps(_body(messages=[_message("request prompt")])), "store": "true"},
        files=[("context", ("ctx.md", "c" * 100)), ("user_prompt", ("user.txt", "u" * 900))],
    )
    assert response.is_success, response.text
    ctx, prompt = response.headers["x-muse-file-ids"].split(",")
    assert client.get(_path(ctx) + "/content").text == "c" * 100
    assert client.get(_path(prompt) + "/content").text == "u" * 900
    assert client.get(_path(ctx), headers=_OTHER).status_code == 404
    over = client.post(_CHAT, files={"user_prompt": ("another.txt", "a" * 25)})
    assert over.status_code == 413 and over.json()["error"]["code"] == "file_quota_exceeded"
    assert len(client.get(_FILES).json()["data"]) == 2 and len(runtime.sent) == 1


def test_file_expansion_budget_and_disabled_routes(runtime: Harness) -> None:
    client = runtime.client
    file_id = _upload(client, text="x" * 4001).json()["id"]
    _change(runtime, max_prompt_chars=4000)
    body = _body(muse_files={"user_prompt": file_id})
    too_large = client.post(_CHAT, json=body)
    assert too_large.status_code == 413 and too_large.json()["error"]["code"] == "request_too_large"
    _change(runtime, files_enabled=False)
    for response in (
        _upload(client),
        client.get(_FILES),
        client.get(_path(file_id)),
        client.get(_path(file_id) + "/content"),
        client.delete(_path(file_id)),
        client.post(_CHAT, json=body),
        client.post(_CHAT, files={"user_prompt": ("test.txt", "ok")}),
    ):
        assert (
            response.status_code == 404 and response.json()["error"]["code"] == "api_files_disabled"
        )
    assert not runtime.sent
    assert client.post(_CHAT, json=_body()).is_success
    assert client.get(_STATUS).json()["files"]["count"] == 1


def test_tools_disabled_ignores_tools_file_definitions(runtime: Harness) -> None:
    client = runtime.client
    file_id = _upload(client, "empty.json", "{}").json()["id"]
    _change(runtime, tools_enabled=False)
    body = _body(muse_files={"tools": file_id})
    response = client.post(_CHAT, json=body)
    assert response.is_success and response.headers["x-muse-tools"] == "disabled"
    required = client.post(_CHAT, json=body | {"tool_choice": "required"})
    assert required.status_code == 400 and required.json()["error"]["code"] == "tools_not_supported"
    assert len(runtime.sent) == 1 and "JSON Schema:" not in runtime.sent[-1][0]


def test_logs_and_activity_only_use_redacted_upload_metadata(
    runtime: Harness,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    secret_name = "private-billing-export.txt"
    secret_content = "private-billing-record-101"
    secret_prompt = "private-client-prompt-909"
    secret_cookie = "cookie-secret-value-123"
    runtime.context.settings.muse_cookie = secret_cookie
    upload = _upload(
        runtime.client, secret_name, secret_content, headers={"Authorization": f"Bearer {_KEY}"}
    ).json()
    runtime.replies.append(
        MuseGatewayError(f"{secret_cookie} {_KEY} {secret_content} {secret_name}")
    )
    response = runtime.client.post(
        _CHAT,
        headers={"Authorization": f"Bearer {_KEY}"},
        json=_body(
            model=secret_cookie,
            messages=[_message(secret_prompt)],
            muse_files={"context": [upload["id"]]},
        ),
    )
    assert response.status_code == 502
    assert secret_content in runtime.sent[-1][0]
    activities = runtime.client.get("/api/activities").json()["activities"]
    evidence = [
        event["metadata"]["files"][0] for event in activities if "files" in event["metadata"]
    ]
    assert len(evidence) == 2
    assert all(
        item["file_id"] == upload["id"] and item["size"] == len(secret_content) for item in evidence
    )
    assert all(set(item) == {"file_id", "size", "sha256", "protocol"} for item in evidence)
    assert all(re.fullmatch(r"[a-f0-9]{12}", item["sha256"]) for item in evidence)
    for secret in (secret_name, secret_content, secret_prompt, secret_cookie, _KEY):
        assert secret not in caplog.text + json.dumps(activities) + response.text
