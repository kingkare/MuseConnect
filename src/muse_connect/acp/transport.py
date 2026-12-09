"""ACP's local Muse gateway and authenticated HTTP bridge transports."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from muse_connect.acp.context import AcpThreadRegistry
from muse_connect.config import Settings
from muse_connect.models import AcpBridgeStatus, AcpRemoteThread, Attachment, MuseReply
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError, MuseGatewayError
from muse_connect.proxy import ProxyManager
from muse_connect.store import StateStore

DeltaCallback = Callable[[str], Awaitable[None]]
USER_REQUEST_SEPARATOR = "\n\nUser request:\n"


class AcpMuseTransport(ABC):
    scope = "local"

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def create_thread(self, title: str) -> str: ...

    @abstractmethod
    async def send_prompt(
        self,
        thread_id: str,
        text: str,
        *,
        mode: str = "local_coding",
        attachments: list[Attachment] | None = None,
        on_delta: DeltaCallback | None = None,
    ) -> MuseReply: ...

    @abstractmethod
    async def delete_thread(self, thread_id: str) -> bool: ...

    @abstractmethod
    async def list_acp_threads(self) -> list[AcpRemoteThread]: ...


async def load_acp_proxy_policy(settings: Settings) -> ProxyManager:
    manager = ProxyManager(settings)
    if settings.db_path.is_file():
        store = StateStore(settings.db_path)
        try:
            await store.initialize(read_only=True)
            await manager.load_from_store(store)
        finally:
            await store.close()
    return manager


async def create_muse_thread(muse: MuseClient, title: str) -> AcpRemoteThread:
    session = await muse.create_session(title)
    if not session.session_id or session.is_main:
        raise MuseGatewayError("Muse did not return a side thread ID.")
    return AcpRemoteThread(session_id=session.session_id, title=title or session.title)


async def send_muse_prompt(
    muse: MuseClient,
    thread_id: str,
    text: str,
    *,
    mode: str = "local_coding",
    attachments: list[Attachment] | None = None,
) -> MuseReply:
    from muse_connect.muse.mock import MockMuseGateway

    if mode == "local_coding" and type(muse) is MockMuseGateway:
        # The offline gateway echoes its input verbatim. Keep the mock transcript
        # readable and ensure an echoed example cannot turn into a real tool call.
        _, separator, user_text = text.partition(USER_REQUEST_SEPARATOR)
        text = (user_text if separator else text).replace("<muse_tool", "&lt;muse_tool")
    if attachments:
        return await muse.send_message(text, session_id=thread_id, attachments=attachments)
    return await muse.send_message(text, session_id=thread_id)


async def delete_muse_thread(muse: MuseClient, thread_id: str) -> bool:
    """Called only with an ID from an ACP ownership ledger."""
    from muse_connect.muse.gateway import MuseGateway
    from muse_connect.muse.mock import MockMuseGateway

    if not thread_id:
        return False
    if (delete := getattr(muse, "delete_session", None)) is not None:
        return await delete(thread_id) is not False
    if isinstance(muse, MockMuseGateway):
        muse._sessions.pop(thread_id, None)
        muse._histories.pop(thread_id, None)
        return True
    if isinstance(muse, MuseGateway):
        from muse_cli.cli import session_op

        # The gateway has no public delete method. Reuse its serialized,
        # authenticated RPC and the installed SDK's session.delete operation.
        await muse._rpc("删除 ACP 会话", lambda sdk: session_op(sdk, "delete", thread_id, None))
        return True
    return False


class LocalMuseAcpTransport(AcpMuseTransport):
    def __init__(
        self,
        settings: Settings,
        *,
        mock: bool = False,
        proxy_manager: ProxyManager | None = None,
    ) -> None:
        self.settings = settings
        self.mock = mock or settings.muse_connect_mock
        self.scope = "local:mock" if self.mock else "local"
        self.registry = AcpThreadRegistry(settings.data_dir, self.scope)
        self.proxy_manager = proxy_manager
        self._muse: MuseClient | None = None

    @property
    def muse(self) -> MuseClient:
        if self._muse is None:
            raise MuseGatewayError("The ACP transport is not connected.")
        return self._muse

    async def connect(self) -> None:
        if self._muse is not None:
            return
        if self.proxy_manager is None:
            self.proxy_manager = await load_acp_proxy_policy(self.settings)
        if self.mock:
            from muse_connect.muse.mock import MockMuseGateway

            self._muse = MockMuseGateway(self.settings)
        else:
            from muse_connect.muse.gateway import MuseGateway

            self._muse = MuseGateway(self.settings, proxy_manager=self.proxy_manager)
        await self.muse.connect()

    async def close(self) -> None:
        muse, self._muse = self._muse, None
        if muse is not None:
            await muse.close()

    async def create_thread(self, title: str) -> str:
        thread = await create_muse_thread(self.muse, title)
        self.registry.put(thread)
        return thread.session_id

    async def send_prompt(
        self,
        thread_id: str,
        text: str,
        *,
        mode: str = "local_coding",
        attachments: list[Attachment] | None = None,
        on_delta: DeltaCallback | None = None,
    ) -> MuseReply:
        if self.registry.get(thread_id) is None:
            raise MuseGatewayError("ACP thread not found.")
        self.registry.touch(thread_id)
        reply = await send_muse_prompt(
            self.muse, thread_id, text, mode=mode, attachments=attachments
        )
        self.registry.touch(thread_id, count_turn=True)
        # MuseClient.on_progress delivers untyped, replaceable snapshots and
        # commentary. Only committed reply text is safe to append to ACP.
        if on_delta is not None:
            await on_delta(reply.text)
        return reply

    async def delete_thread(self, thread_id: str) -> bool:
        if self.registry.get(thread_id) is None:
            return False
        try:
            deleted = await delete_muse_thread(self.muse, thread_id)
        except MuseAuthError:
            raise
        except MuseError:
            # A thread already deleted on Muse's side is safe to forget.
            if any(session.session_id == thread_id for session in await self.muse.list_sessions()):
                raise
            deleted = True
        if deleted:
            self.registry.discard(thread_id)
        return deleted

    async def list_acp_threads(self) -> list[AcpRemoteThread]:
        tracked = self.registry.list()
        if not tracked:
            return []
        upstream_ids = {session.session_id for session in await self.muse.list_sessions()}
        return [thread for thread in tracked if thread.session_id in upstream_ids]


class RemoteBridgeAcpTransport(AcpMuseTransport):
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        proxy: str | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.port == 0
        ):
            raise ValueError(
                "Use an HTTP(S) MuseConnect server URL without credentials or query parameters."
            )
        if not token.strip():
            raise ValueError("Set ACP_REMOTE_TOKEN or pass --token for the ACP bridge.")
        self.base_url = base_url.rstrip("/")
        self.scope = f"bridge:{self.base_url}"
        self._token = token.strip()
        self._proxy = proxy
        self._http_transport = http_transport
        self._client: httpx.AsyncClient | None = None

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self._token}"},
                proxy=self._proxy,
                trust_env=False,
                timeout=180.0,
                transport=self._http_transport,
            )

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _request(self, method: str, path: str, **kwargs: object) -> dict:
        if self._client is None:
            raise MuseGatewayError("The ACP bridge is not connected.")
        try:
            response = await self._client.request(method, f"api/acp/{path}", **kwargs)
            if response.status_code in {401, 403}:
                raise MuseAuthError("The ACP bridge rejected authentication; check ADMIN_TOKEN.")
            if response.status_code == 503:
                raise MuseAuthError("The ACP bridge's Muse gateway is not authenticated.")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
        except httpx.HTTPStatusError as exc:
            raise MuseGatewayError(
                f"ACP bridge request failed (HTTP {exc.response.status_code})."
            ) from None
        except (httpx.HTTPError, ValueError):
            raise MuseGatewayError(
                "ACP bridge request failed; check the URL and connectivity."
            ) from None
        return payload

    async def create_thread(self, title: str) -> str:
        payload = await self._request("POST", "sessions", json={"title": title})
        try:
            session = AcpRemoteThread.model_validate(payload.get("session"))
        except ValidationError:
            raise MuseGatewayError("Invalid ACP bridge session response.") from None
        return session.session_id

    async def send_prompt(
        self,
        thread_id: str,
        text: str,
        *,
        mode: str = "local_coding",
        attachments: list[Attachment] | None = None,
        on_delta: DeltaCallback | None = None,
    ) -> MuseReply:
        body: dict[str, Any] = {"text": text, "mode": mode}
        if attachments:
            body["attachments"] = [
                a.model_dump(mode="json", exclude={"local_path"}) for a in attachments
            ]
        payload = await self._request(
            "POST",
            f"sessions/{quote(thread_id, safe='')}/prompt",
            json=body,
        )
        try:
            reply = MuseReply.model_validate(payload.get("reply"))
        except ValidationError:
            raise MuseGatewayError("Invalid ACP bridge reply.") from None
        if on_delta is not None:
            await on_delta(reply.text)
        return reply

    async def delete_thread(self, thread_id: str) -> bool:
        payload = await self._request("DELETE", f"sessions/{quote(thread_id, safe='')}")
        return payload.get("ok") is True

    async def list_acp_threads(self) -> list[AcpRemoteThread]:
        payload = await self._request("GET", "status")
        try:
            return AcpBridgeStatus.model_validate(payload).active_remote_threads
        except ValidationError:
            raise MuseGatewayError("Invalid ACP bridge status response.") from None
