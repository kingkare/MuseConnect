"""A SQLite-backed ownership ledger for chats managed by the compatibility API."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from weakref import WeakValueDictionary

from pydantic import BaseModel, TypeAdapter

from muse_connect.acp.transport import delete_muse_thread
from muse_connect.compat.schema import CompatError, Protocol
from muse_connect.config import ApiMode
from muse_connect.models import utc_now
from muse_connect.muse.base import MuseAuthError, MuseClient, MuseError, MuseGatewayError
from muse_connect.proxy import ProxyRequiredError, ProxyValidationError
from muse_connect.store import StateStore

SESSION_INDEX_KEY = "compat:sessions"
CLEANUP_INTERVAL = timedelta(minutes=10)
_LOG = logging.getLogger(__name__)
_PRIVATE_FIELDS = {
    "synced",
    "prefix_hash",
    "reply_hash",
    "reply_count",
    "tools_hash",
    "system_hash",
    "owned",
}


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

    async def _read(self) -> dict[str, SessionRecord]:
        # One KV value commits the index and its records together, including
        # new ephemeral IDs which must be discoverable after a process crash.
        return _INDEX.validate_json(await self.store.get_kv(SESSION_INDEX_KEY) or "{}")

    async def _write(self, records: dict[str, SessionRecord]) -> None:
        await self.store.set_kv(SESSION_INDEX_KEY, _INDEX.dump_json(records).decode("utf-8"))

    async def get(self, entry: str) -> SessionRecord | None:
        return (await self._read()).get(entry)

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

    async def delete(self, key: str) -> bool:
        async with self.lock(key):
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
            return idle_hours > 0 and record.last_used_at < now - timedelta(hours=idle_hours)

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
                        _LOG.warning("API 旁支回收未完成，将保留清理记录。")
                    else:
                        removed += 1
        return removed
