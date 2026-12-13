"""Read the weekly quota for one Muse login, independently of the chat transport."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from typing import Any

from curl_cffi import CurlOpt, requests
from muse_cli import gateway as sdk

from muse_connect.models import utc_now
from muse_connect.proxy import ProxyManager, ProxyRequiredError, ProxyValidationError

_AUTH = "https://muse.ai/api/auth/check"
_SUBSCRIPTION = "https://hatch-api.meta.ai/hatch/subscription"


class QuotaError(Exception):
    """Safe to display; never include upstream response bodies or headers."""


class QuotaAuthError(QuotaError):
    """The login check rejected this session, as distinct from a plan restriction."""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _reset_time(value: Any) -> str | None:
    try:
        if (ts := _number(value)) is not None:
            if ts == 0:
                return None
            return datetime.fromtimestamp(ts / 1000 if ts >= 1e11 else ts, UTC).isoformat()
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.strip())
            if parsed.tzinfo is not None:
                return parsed.astimezone(UTC).isoformat()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def decode_quota(data: dict[str, Any]) -> dict[str, Any]:
    sources = [data, data.get("subscription"), data.get("data"), data.get("result")]
    source = next(
        (
            item
            for item in sources
            if isinstance(item, dict) and isinstance(item.get("usage"), dict)
        ),
        {},
    )
    usage = source.get("usage", {})
    used = _number(usage.get("percent_used", usage.get("percentUsed")))
    if used is None:
        raise QuotaError("Muse 未返回有效的周用量。")

    def field(name: str, alias: str) -> Any:
        for obj in (source, data):
            for key in (name, alias):
                if obj.get(key) is not None:
                    return obj[key]
        return None

    plan = field("usage_row_label", "usageRowLabel")
    return {
        "plan": plan.strip()[:80] if isinstance(plan, str) else "",
        "used_percent": used,
        "remaining_percent": max(0.0, 100 - used),
        "resets_at": _reset_time(usage.get("resets_at", usage.get("resetsAt"))),
        "topup_balance": _number(field("topup_balance", "topupBalance")),
        "topup_total": _number(field("topup_total", "topupTotal")),
        "checked_at": utc_now().isoformat(),
    }


def _request(method: str, url: str, headers: dict[str, str], proxy: str | None) -> dict:
    try:
        # Set both options explicitly. A quota check must neither inherit the
        # environment of an SDK handshake nor hold up other logins.
        response = requests.request(
            method,
            url,
            headers=headers,
            impersonate="chrome",
            timeout=15,
            allow_redirects=False,
            verify=True,
            curl_options={CurlOpt.PROXY: proxy or "", CurlOpt.NOPROXY: ""},
        )
        if response.status_code == 429:
            raise QuotaError("刷新过于频繁，请稍后再试。")
        if response.status_code in (401, 403):
            if url == _AUTH:
                raise QuotaAuthError("请重新登录 Muse。")
            raise QuotaError("当前账号无权读取订阅额度。")
        if response.status_code != 200:
            raise QuotaError(f"额度服务暂不可用（HTTP {response.status_code}）。")
        payload = response.json()
    except QuotaError:
        raise
    except Exception:
        raise QuotaError("额度请求失败，请检查网络与代理。") from None
    if not isinstance(payload, dict):
        raise QuotaError("额度响应格式异常。")
    return payload


async def fetch_quota(cookie: str, proxy: ProxyManager) -> dict[str, Any]:
    try:
        auth_proxy = proxy.resolve("muse", target_url=_AUTH)
        api_proxy = proxy.resolve("muse", target_url=_SUBSCRIPTION)
    except (ProxyRequiredError, ProxyValidationError):
        raise QuotaError("请先配置可用的 Muse 代理。") from None
    auth = await asyncio.to_thread(_request, "POST", _AUTH, sdk._hatch_headers(cookie), auth_proxy)
    token = auth.get("access_token")
    if not isinstance(token, str) or not token.strip() or "\n" in token or "\r" in token:
        raise QuotaError("请重新验证 Muse 登录。")
    # Separate requests: the subscription endpoint receives the bearer, never the cookie.
    subscription = await asyncio.to_thread(
        _request,
        "GET",
        _SUBSCRIPTION,
        {
            "Authorization": f"Bearer {token}",
            "X-API-Version": "1.0.0",
            "Accept": "application/json",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/",
        },
        api_proxy,
    )
    return decode_quota(subscription)
