"""Public /v1 transport and the administrator's compatibility controls."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from muse_connect.compat.engine import CompatEngine, TurnReady, TurnTarget, gateway_error
from muse_connect.compat.prompt import ToolPolicy, Transcript
from muse_connect.compat.protocol import WireResponse
from muse_connect.compat.schema import CompatError, CompatRequest, CompatResult, Protocol, digest
from muse_connect.compat.schema import parse_request as normalize_request
from muse_connect.config import ApiMode, Settings
from muse_connect.muse.base import MuseError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError
from muse_connect.web.auth import token_matches, verify_admin_request

_MAX_BODY_BYTES = 20 * 1024 * 1024
_KEEP_ALIVE_SECONDS = 8.0
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]*")
_MODES = ("side", "main", "ephemeral")
_MODEL_MODES: dict[str, ApiMode] = {
    "muse-side": "side",
    "muse-main": "main",
    "muse-ephemeral": "ephemeral",
}
_MODELS = [
    {"id": "muse", "mode": "default", "description": "使用服务器配置的默认模式"},
    {"id": "muse-side", "mode": "side", "description": "按 API 会话复用 Muse 旁支"},
    {"id": "muse-main", "mode": "main", "description": "写入 Muse 主对话"},
    {"id": "muse-ephemeral", "mode": "ephemeral", "description": "每次使用临时旁支，回复后回收"},
]
_ENDPOINTS = [
    "/v1/models",
    "/v1/models/{id}",
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
]


def _api_keys(settings: Settings) -> list[str]:
    return settings.api_keys.replace(",", " ").split()


def _authorize(request: Request, settings: Settings, keys: list[str]) -> str:
    if not settings.api_enabled:
        raise CompatError("API 兼容接口未启用。", 404, "api_disabled")
    if not keys:
        try:
            verify_admin_request(request, settings)
        except HTTPException:
            raise CompatError("请配置 API_KEYS 或 ADMIN_TOKEN 后从其他主机访问。", 403) from None
        return "loopback"
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    candidates = (
        bearer.strip() if scheme.lower() == "bearer" else "",
        request.headers.get("x-api-key", "").strip(),
    )
    for candidate in candidates:
        if candidate and any(token_matches(candidate, key) for key in keys):
            return digest(candidate)
    raise CompatError("请提供有效的 API 密钥。", 401, "invalid_api_key")


def _safe_label(value: str, keys: list[str], fallback: str) -> str:
    if not _IDENTIFIER.fullmatch(value) or any(key in value for key in keys):
        return fallback
    return value


def _client_label(request: Request, keys: list[str]) -> str:
    agent = request.headers.get("user-agent", "").strip()
    lower = agent.lower()
    for marker, label in (
        ("claude", "Claude Code"),
        ("codex", "Codex CLI"),
        ("cherrystudio", "Cherry Studio"),
        ("cherry studio", "Cherry Studio"),
        ("openai", "OpenAI SDK"),
        ("anthropic", "Anthropic SDK"),
    ):
        if marker in lower:
            return label
    product = agent.split(maxsplit=1)[0].partition("/")[0] if agent else ""
    return _safe_label(product, keys, "客户端")[:32]


def _target(
    request: Request, body: CompatRequest, settings: Settings, fingerprint: str, keys: list[str]
) -> TurnTarget:
    pin = request.headers.get("x-muse-session", "").strip()
    override = request.headers.get("x-muse-mode", "").strip().lower()
    if override and override not in _MODES:
        raise CompatError("X-Muse-Mode 请选择 side、main 或 ephemeral。")
    if pin:
        mode: ApiMode = "side"
    elif override:
        mode = cast("ApiMode", override)
    else:
        model = body.model.lower()
        mode = _MODEL_MODES.get(
            model, "ephemeral" if "haiku" in model else settings.api_default_mode
        )
    explicit = request.headers.get("x-muse-conversation", "").strip()
    system_hash = body.system_hash
    if explicit:
        hint = ("explicit", explicit)
    elif body.client_hint:
        hint = ("hint", body.client_hint)
    else:
        first = next((msg for msg in body.messages if msg.role == "user"), body.messages[0])
        hint = ("first_message", digest(first.canonical()))
    key = digest((fingerprint, hint, "" if explicit else system_hash, mode, body.model))[:32]
    return TurnTarget(
        key,
        mode,
        system_hash,
        _client_label(request, keys),
        _safe_label(body.model, keys, "自定义模型"),
        pin,
    )


def _invalid_constant(_value: str) -> Any:
    raise ValueError


def _finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError
    return parsed


async def _json_body(request: Request, *, optional: bool = False) -> dict[str, Any]:
    too_large = CompatError("请求体超过 20 MiB，请缩短历史或缩小附件。", 413, "request_too_large")
    try:
        if int(request.headers.get("content-length", 0)) > _MAX_BODY_BYTES:
            raise too_large
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_BODY_BYTES:
                raise too_large
            raw.extend(chunk)
        if optional and not raw.strip():
            return {}
        body = json.loads(raw, parse_constant=_invalid_constant, parse_float=_finite_float)
    except (ValueError, ClientDisconnect, RecursionError):
        raise CompatError("请提交有效的 JSON 对象。") from None
    if not isinstance(body, dict):
        raise CompatError("请提交有效的 JSON 对象。")
    return body


def _error(error: CompatError, protocol: Protocol) -> JSONResponse:
    return JSONResponse(error.payload(protocol), status_code=error.status)


def missing_route(path: str) -> JSONResponse:
    protocol: Protocol = "anthropic" if path.partition("/")[0] == "messages" else "openai"
    return _error(CompatError("接口不存在。", 404), protocol)


async def _stream(
    renderer: WireResponse, started: TurnReady, task: asyncio.Task[CompatResult]
) -> AsyncIterator[str]:
    yield renderer.opening(started.input_tokens)
    while not task.done():
        finished, _ = await asyncio.wait({task}, timeout=_KEEP_ALIVE_SECONDS)
        if not finished:
            yield renderer.keep_alive()
    try:
        result = await asyncio.shield(task)
    except CompatError as exc:
        yield renderer.error(exc)
        return
    for chunk in renderer.completion(result):
        yield chunk


def public_router(engine: CompatEngine, created: datetime) -> APIRouter:
    router = APIRouter(prefix="/v1")
    settings = engine.settings
    models = {
        info["id"]: {
            "id": info["id"],
            "object": "model",
            "created": int(created.timestamp()),
            "owned_by": "muse-connect",
            "type": "model",
            "lifecycle": "active",
            "display_name": info["id"],
            "created_at": created.astimezone(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
        }
        for info in _MODELS
    }

    async def serve(
        request: Request,
        protocol: Protocol,
        action: Literal["models", "model", "count", "turn"] = "turn",
        model_id: str = "",
    ) -> Response:
        audit = engine.begin(protocol)
        delegated = False
        failed = True
        try:
            keys = _api_keys(settings)
            if settings.admin_token:
                keys.append(settings.admin_token)
            fingerprint = _authorize(request, settings, keys)
            audit.authorized = True
            if action == "models":
                failed = False
                return JSONResponse(
                    {
                        "object": "list",
                        "data": list(models.values()),
                        "has_more": False,
                        "first_id": next(iter(models)),
                        "last_id": next(reversed(models)),
                    }
                )
            if action == "model":
                if model_id not in models:
                    raise CompatError("模型不存在。", 404, "model_not_found")
                audit.model = _safe_label(model_id, keys, "自定义模型")
                failed = False
                return JSONResponse(models[model_id])
            body = normalize_request(await _json_body(request), protocol)
            body.model.encode("utf-8")
            target = _target(request, body, settings, fingerprint, keys)
            audit.key, audit.model, audit.mode = target.key, target.display_model, target.mode
            if action == "count":
                audit.input_tokens = Transcript(
                    body, ToolPolicy(body, settings.api_tools_enabled)
                ).input_tokens()
                failed = False
                return JSONResponse({"input_tokens": audit.input_tokens})

            renderer = WireResponse(body)
            ready, task = engine.start(body, target, audit)
            delegated = True
            started = await asyncio.shield(ready)
            if body.stream and started is not None:
                return StreamingResponse(
                    _stream(renderer, started, task),
                    media_type="text/event-stream",
                    headers={
                        **started.headers,
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                    },
                )
            result = await asyncio.shield(task)
            return JSONResponse(renderer.json(result), headers=started.headers if started else {})
        except CompatError as exc:
            return _error(exc, protocol)
        except (ValueError, RecursionError):
            return _error(CompatError("请检查消息与工具定义中的字符或 JSON 数值。"), protocol)
        finally:
            if not delegated:
                await engine.finish(audit, failed)

    @router.get("/models")
    async def list_models(request: Request) -> Response:
        return await serve(request, "openai", "models")

    @router.get("/models/{model_id}")
    async def get_model(request: Request, model_id: str) -> Response:
        return await serve(request, "openai", "model", model_id)

    @router.post("/chat/completions")
    async def chat(request: Request) -> Response:
        return await serve(request, "openai")

    @router.post("/messages")
    async def messages(request: Request) -> Response:
        return await serve(request, "anthropic")

    @router.post("/messages/count_tokens")
    async def count_tokens(request: Request) -> Response:
        return await serve(request, "anthropic", "count")

    @router.post("/responses")
    async def responses(request: Request) -> Response:
        return await serve(request, "responses")

    @router.api_route(
        "/{path:path}",
        methods=["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def unknown(path: str) -> JSONResponse:
        return missing_route(path)

    return router


def admin_router(engine: CompatEngine) -> APIRouter:
    router = APIRouter(prefix="/compat")
    settings = engine.settings

    @router.get("/status")
    async def status() -> dict[str, Any]:
        return {
            "enabled": settings.api_enabled,
            "default_mode": settings.api_default_mode,
            "tools_enabled": settings.api_tools_enabled,
            "keys_configured": bool(_api_keys(settings)),
            "admin_token_configured": bool(settings.admin_token),
            "models": _MODELS,
            "endpoints": _ENDPOINTS,
            "sessions": await engine.sessions.visible(),
            "stats": {
                "requests_total": engine.requests_total,
                "active_requests": engine.active_requests,
                "errors_total": engine.errors_total,
            },
        }

    @router.delete("/sessions/{conversation_key}")
    async def delete(conversation_key: str) -> dict[str, Any]:
        try:
            removed = await engine.sessions.delete(conversation_key)
        except (MuseError, ProxyRequiredError, ProxyValidationError, TimeoutError) as exc:
            error = gateway_error(exc)
            raise HTTPException(error.status, str(error)) from None
        return {"ok": True, "removed": removed, "conversation_key": conversation_key}

    @router.post("/cleanup")
    async def cleanup(request: Request) -> dict[str, Any]:
        try:
            body = await _json_body(request, optional=True)
            all_sessions = body.get("all", False)
            if not isinstance(all_sessions, bool):
                raise CompatError("all 须为布尔值。")
        except CompatError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        removed = await engine.sessions.cleanup(
            settings.api_side_idle_hours, all_sessions=all_sessions
        )
        return {"ok": True, "removed": removed}

    return router
