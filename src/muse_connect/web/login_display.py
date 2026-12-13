"""Short lived, same-origin access to the isolated Compose login screen."""

from __future__ import annotations

import asyncio
import secrets
from asyncio import open_connection
from contextlib import suppress
from time import monotonic

from fastapi import HTTPException, WebSocket, WebSocketDisconnect


class LoginDisplay:
    """One viewer per attempt. The destination is fixed and has no public port."""

    def __init__(self) -> None:
        self._grant = ""
        self._valid_until = 0.0
        self._attached = False
        self._closed = asyncio.Event()

    def issue(self) -> str:
        if self._closed.is_set() or self._attached:
            raise HTTPException(409, "登录窗口已关闭或正在使用。")
        self._grant = secrets.token_urlsafe(32)
        self._valid_until = monotonic() + 10
        return self._grant

    def stop(self) -> None:
        self._grant = ""
        self._closed.set()

    def _claim(self, grant: str) -> bool:
        if (
            not self._grant
            or not grant.isascii()
            or monotonic() >= self._valid_until
            or not secrets.compare_digest(self._grant, grant)
        ):
            return False
        self._grant = ""
        self._attached = True
        return True

    async def connect(self, socket: WebSocket) -> None:
        await socket.accept()
        # The regular admin API issues a single-use grant. Keep it out of URLs,
        # proxy logs and WebSocket protocol headers.
        try:
            async with asyncio.timeout(5):
                hello = await socket.receive()
            if not self._claim(hello.get("text") or ""):
                await socket.close(code=1008)
                return
        except (TimeoutError, WebSocketDisconnect, RuntimeError):
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=1008)
            return

        try:
            async with asyncio.timeout(5):
                reader, writer = await open_connection("muse-browser", 5900)
            try:
                if not self._closed.is_set():
                    await self._stream(socket, reader, writer)
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
        except (OSError, WebSocketDisconnect):
            pass
        finally:
            self._attached = False
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=1000 if self._closed.is_set() else 1011)

    async def _stream(
        self, socket: WebSocket, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        async def to_viewer():
            while not self._closed.is_set() and (chunk := await reader.read(65536)):
                if self._closed.is_set():
                    return
                await socket.send_bytes(chunk)

        async def to_browser():
            while not self._closed.is_set():
                event = await socket.receive()
                data = event.get("bytes")
                if self._closed.is_set() or not data or len(data) > 65536:
                    return
                writer.write(data)
                await writer.drain()

        tasks = [
            asyncio.create_task(coro) for coro in (to_viewer(), to_browser(), self._closed.wait())
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
