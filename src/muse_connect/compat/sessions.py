"""A SQLite-backed ownership ledger for chats managed by the compatibility API."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from weakref import WeakValueDictionary

from pydantic import BaseModel, TypeAdapter

from muse_connect.acp.transport import delete_muse_thread
from muse_connect.compat.audit import redacted_log
from muse_connect.compat.schema import CompatError, Protocol, digest
from muse_connect.config import ApiMode
from muse_connect.models import utc_now
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError, MuseGatewayError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError
from muse_connect.store import StateStore

SESSION_INDEX_KEY = "compat:sessions"
CLEANUP_INTERVAL = timedelta(minutes=10)
_LOG = logging.getLogger(__name__)
_CONVERSATION_ID = re.compile(r"[A-Za-z0-9_.:@-]{1,128}")
_PRIVATE_FIELDS = {
    "synced",
    "prefix_hash",
    "reply_hash",
    "reply_count",
    "tools_hash",
    "system_hash",
    "owned",
    "owner",
    "rebuilds",
    "expires_at",
}


def conversation_id(value: object) -> str:
    if not isinstance(value, str) or not _CONVERSATION_ID.fullmatch(value):
        raise CompatError(
            "conversation_id 须为 1 至 128 个 ASCII 字母、数字或 _.:@- 中的字符。",
            code="invalid_conversation_id",
            param="conversation_id",
        )
    return value


def conversation_key(owner: str, logical_id: str) -> str:
    return digest((owner, logical_id))[:32]


def expiry(last_used_at: datetime, hours: int) -> datetime | None:
    return last_used_at + timedelta(hours=hours) if hours else None


class SessionRecord(BaseModel):
    conversation_key: str
    session_id: str | None
    mode: ApiMode
    title: str
    client: str
    model: str
    protocol: Protocol
    turns: int = 0
    created_at: datetime
    last_used_at: datetime
    synced: int = 0
    prefix_hash: str = ""
    reply_hash: str = ""
    reply_count: int = 0
    tools_hash: str = ""
    system_hash: str = ""
    owned: bool = False
    owner: str = ""
    conversation_id: str | None = None
    rebuilds: int = 0
    expires_at: datetime | None = None

    def expired(self, now: datetime, idle_hours: int) -> bool:
        deadline = expiry(self.last_used_at, idle_hours)
        return deadline is not None and deadline <= now

    def public(self, idle_hours: int) -> dict:
        deadline = expiry(self.last_used_at, idle_hours)
        return {
            "id": self.conversation_id,
            "object": "conversation",
            "mode": self.mode,
            "session_id": self.session_id,
            "created_at": int(self.created_at.timestamp()),
            "last_used_at": int(self.last_used_at.timestamp()),
            "expires_at": int(deadline.timestamp()) if deadline is not None else None,
            "turns": self.turns,
        }


_INDEX = TypeAdapter(dict[str, SessionRecord])


class CompatSessions:
    def __init__(self, store: StateStore, muse: MuseClient) -> None:
        self.store = store
        self.muse = muse
        self._locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._write_lock = asyncio.Lock()

    def _lock(self, namespace: str, key: str) -> asyncio.Lock:
        ident = (namespace, key)
        lock = self._locks.get(ident)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[ident] = lock
        return lock

    def lock(self, entry: str) -> asyncio.Lock:
        return self._lock("entry", entry)

    @asynccontextmanager
    async def locked(self, entry: str, timeout: int) -> AsyncIterator[None]:
        lock = self.lock(entry)
        try:
            async with asyncio.timeout(timeout):
                await lock.acquire()
        except TimeoutError:
            raise CompatError(
                "此会话仍在处理上一轮请求，请稍后重试。", 409, "conversation_busy", action="retry"
            ) from None
        try:
            yield
        finally:
            lock.release()

    async def _read(self) -> dict[str, SessionRecord]:
        # One KV value commits the index and its records together, including
        # new ephemeral IDs which must be discoverable after a process crash.
        return _INDEX.validate_json(await self.store.get_kv(SESSION_INDEX_KEY) or "{}")

    async def _write(self, records: dict[str, SessionRecord]) -> None:
        await self.store.set_kv(SESSION_INDEX_KEY, _INDEX.dump_json(records).decode("utf-8"))

    async def get(self, entry: str) -> SessionRecord | None:
        return (await self._read()).get(entry)

    async def claim_legacy(
        self, key: str, legacy_key: str, owner: str, logical_id: str, timeout: int
    ) -> SessionRecord | None:
        # Only the original fingerprint path can recover a pre-v2 mapping.
        async with self.locked(legacy_key, timeout), self._write_lock:
            records = await self._read()
            old = records.get(legacy_key)
            if old is None or old.conversation_id is not None:
                return None
            old.conversation_key = key
            old.conversation_id = logical_id
            old.owner = owner
            records[key] = old
            del records[legacy_key]
            await self._write(records)
            return old

    async def save(self, entry: str, record: SessionRecord) -> None:
        async with self._write_lock:
            records = await self._read()
            if (
                record.mode == "side"
                and record.owned
                and any(
                    item.session_id == record.session_id and not item.owned
                    for item in records.values()
                )
            ):
                # A pin may have taken ownership out of our hands while we sent.
                record = record.model_copy(update={"owned": False})
            records[entry] = record
            await self._write(records)

    async def pin(self, session_id: str) -> None:
        async with self._lock("thread", session_id):
            if not any(
                session.session_id == session_id and not session.is_main
                for session in await self.muse.list_sessions()
            ):
                raise CompatError("找不到指定的 Muse 旁支对话。", 400, "invalid_session")
            async with self._write_lock:
                records = await self._read()
                matches = [record for record in records.values() if record.session_id == session_id]
                if any(record.mode == "ephemeral" for record in matches):
                    raise CompatError("请选择持久旁支对话。", 400, "invalid_session")
                for record in matches:
                    record.owned = False
                if matches:
                    await self._write(records)

    async def visible(self) -> list[dict]:
        records = sorted(
            (await self._read()).values(), key=lambda row: row.last_used_at, reverse=True
        )
        return [
            row.model_dump(mode="json", exclude=_PRIVATE_FIELDS)
            for row in records
            if row.mode != "ephemeral"
        ]

    async def for_owner(self, owner: str, idle_hours: int) -> list[dict]:
        now = utc_now()
        rows = sorted((await self._read()).values(), key=lambda row: row.last_used_at, reverse=True)
        return [
            row.public(idle_hours) for row in rows
            if row.owner == owner and row.mode != "ephemeral" and not row.expired(now, idle_hours)
        ]

    async def _forget(self, entry: str) -> None:
        async with self._write_lock:
            rows = await self._read()
            rows.pop(entry, None)
            await self._write(rows)

    async def _delete_owned(self, session_id: str) -> None:
        try:
            if await delete_muse_thread(self.muse, session_id):
                return
        except MuseAuthError:
            raise
        except MuseError:
            # The owner may already have deleted this side chat on Muse.
            if any(session.session_id == session_id for session in await self.muse.list_sessions()):
                raise
            return
        raise MuseGatewayError("Muse 旁支对话删除失败。")

    async def remove_locked(self, entry: str, record: SessionRecord) -> None:
        """Remove a mapping while holding its entry lock; only delete owned side chats."""
        if record.session_id and record.mode != "main" and record.owned:
            async with self._lock("thread", record.session_id):
                current = await self.get(entry)
                if current is None or current.owned:
                    await self._delete_owned(record.session_id)
                await self._forget(entry)
        else:
            await self._forget(entry)

    async def delete(self, key: str, timeout: int) -> bool:
        async with self.locked(key, timeout):
            record = await self.get(key)
            if record is None or record.mode == "ephemeral":
                return False
            await self.remove_locked(key, record)
            return True

    async def cleanup(
        self, idle_hours: int, *, all_sessions: bool = False, auto: bool = False
    ) -> int:
        now = utc_now()

        def eligible(record: SessionRecord) -> bool:
            if record.mode == "ephemeral":
                return record.last_used_at < now - CLEANUP_INTERVAL
            if all_sessions:
                return True
            if auto and (record.mode != "side" or not record.owned):
                return False
            return record.expired(now, idle_hours)

        removed = 0
        for entry, record in (await self._read()).items():
            if not eligible(record):
                continue
            lock = self.lock(entry)
            if lock.locked():
                continue
            async with lock:
                current = await self.get(entry)
                if current is not None and eligible(current):
                    try:
                        await self.remove_locked(entry, current)
                    except (MuseError, ProxyRequiredError, ProxyValidationError, TimeoutError):
                        # Keep ownership on failure so a later cleanup can retry.
                        redacted_log(_LOG, logging.WARNING, "API 旁支回收未完成，将保留清理记录。")
                    else:
                        removed += 1
        return removed
