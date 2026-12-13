"""Safe diagnostic fields shared by IM, Web and background operations."""

from __future__ import annotations

import httpx

from muse_connect.muse.base import MuseGatewayError
from muse_connect.proxy import ProxyRequiredError


class MuseRequestError(MuseGatewayError):
    """Keep transport facts when discarding the upstream message and URL."""

    def __init__(self, message: str, *, timeout: bool = False, status: int | None = None):
        super().__init__(message)
        self.timeout = timeout
        self.status_code = status


def failure_fields(error: Exception) -> dict[str, str | int]:
    if isinstance(error, ProxyRequiredError) or isinstance(error.__cause__, ProxyRequiredError):
        return {"failure": "proxy"}
    if isinstance(error, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(error, MuseRequestError) and error.timeout
    ):
        return {"failure": "timeout"}
    if isinstance(error, (ConnectionError, httpx.NetworkError)):
        return {"failure": "connection"}
    status = (
        error.response.status_code
        if isinstance(error, httpx.HTTPStatusError)
        else getattr(error, "status_code", None)
    )
    if type(status) is int and 100 <= status <= 599:
        return {"status_code": status}
    return {}
