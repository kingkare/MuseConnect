"""Private, expiring text blobs indexed by the application's StateStore."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field

from muse_connect.compat.schema import CompatError
from muse_connect.models import utc_now
from muse_connect.store import StateStore

FILE_INDEX_KEY = "compat:files"
_FILE_ID = re.compile(r"file-[0-9a-f]{24}")


class FileRecord(BaseModel):
    id: str = Field(pattern=r"^file-[0-9a-f]{24}$")
    owner: str
    filename: str
    purpose: str
    kind: str
    bytes: int
    sha256: str
    created_at: datetime
    expires_at: datetime

    def public(self) -> dict:
        return {
            "id": self.id,
            "object": "file",
            "bytes": self.bytes,
            "created_at": int(self.created_at.timestamp()),
            "expires_at": int(self.expires_at.timestamp()),
            "filename": self.filename,
            "purpose": self.purpose,
            "status": "processed",
        }


class _Index(BaseModel):
    files: dict[str, FileRecord] = Field(default_factory=dict)
    # Keep only ownership of expired IDs, so stale refs stay distinguishable from
    # unknown or other users' IDs after both the blob and its metadata are gone.
    expired: dict[str, str] = Field(default_factory=dict)


@dataclass(slots=True)
class Upload:
    record: FileRecord
    stream: BinaryIO

    def text(self) -> str:
        self.stream.seek(0)
        return self.stream.read().decode("utf-8")


def _missing() -> CompatError:
    return CompatError("找不到此文件。", 404, "file_not_found")


class CompatFiles:
    def __init__(self, store: StateStore, directory: Path) -> None:
        self.store = store
        self.directory = directory
        self._lock = asyncio.Lock()
        self._uploads: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def _read(self) -> _Index:
        return _Index.model_validate_json(await self.store.get_kv(FILE_INDEX_KEY) or "{}")

    async def _write(self, index: _Index) -> None:
        await self.store.set_kv(FILE_INDEX_KEY, index.model_dump_json())

    def _path(self, record: FileRecord) -> Path:
        return self.directory / f"{record.id}.txt"

    def _active(self, record: FileRecord, now: datetime) -> bool:
        return record.expires_at > now and self._path(record).is_file()

    @asynccontextmanager
    async def upload_slot(self, owner: str, total_limit: int) -> AsyncIterator[int]:
        # Reserve against a stable per-owner total for the whole streaming upload.
        # Other keys can upload concurrently; deletes only free more space.
        lock = self._uploads.get(owner)
        if lock is None:
            lock = self._uploads[owner] = asyncio.Lock()
        async with lock:
            yield max(0, total_limit - sum(record.bytes for record in await self.list(owner)))

    async def put(self, uploads: list[Upload]) -> None:
        if not uploads:
            return
        async with self._lock:
            index = await self._read()
            self.directory.mkdir(parents=True, exist_ok=True)
            written = []
            try:
                for upload in uploads:
                    path = self._path(upload.record)
                    fd = os.open(
                        path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                        0o600,
                    )
                    written.append(path)
                    with os.fdopen(fd, "wb") as target:
                        upload.stream.seek(0)
                        shutil.copyfileobj(upload.stream, target)
                    index.files[upload.record.id] = upload.record
                await self._write(index)
            except Exception:
                for path in written:
                    path.unlink(missing_ok=True)
                raise

    async def list(self, owner: str | None = None) -> list[FileRecord]:
        async with self._lock:
            now = utc_now()
            active = [
                record
                for record in (await self._read()).files.values()
                if (owner is None or record.owner == owner) and self._active(record, now)
            ]
        return sorted(active, key=lambda record: record.created_at, reverse=True)

    def _select(self, index: _Index, owner: str, file_id: str, reference: bool) -> FileRecord:
        if not _FILE_ID.fullmatch(file_id):
            raise _missing()
        record = index.files.get(file_id)
        if record is not None and record.owner == owner:
            if record.expires_at > utc_now():
                if self._path(record).is_file():
                    return record
                raise _missing()
            expired = True
        else:
            expired = index.expired.get(file_id) == owner
        if expired and reference:
            raise CompatError("引用的文件已过期，请重新上传。", code="file_expired")
        raise _missing()

    async def get(
        self, owner: str, file_id: str, *, content: bool = False, reference: bool = False
    ) -> tuple[FileRecord, bytes]:
        async with self._lock:
            record = self._select(await self._read(), owner, file_id, reference)
            try:
                return record, self._path(record).read_bytes() if content else b""
            except FileNotFoundError:
                raise _missing() from None

    async def delete(self, owner: str, file_id: str) -> None:
        async with self._lock:
            index = await self._read()
            record = self._select(index, owner, file_id, False)
            self._path(record).unlink(missing_ok=True)
            del index.files[file_id]
            await self._write(index)

    async def cleanup(self) -> int:
        async with self._lock:
            index = await self._read()
            now = utc_now()
            removed = 0
            for file_id, record in list(index.files.items()):
                path = self._path(record)
                if record.expires_at <= now:
                    path.unlink(missing_ok=True)
                    index.expired[file_id] = record.owner
                elif path.is_file():
                    continue
                del index.files[file_id]
                removed += 1
            if removed:
                await self._write(index)
            for path in self.directory.glob("file-*.txt"):
                if (
                    _FILE_ID.fullmatch(path.stem)
                    and path.stem not in index.files
                    and path.is_file()
                ):
                    path.unlink(missing_ok=True)
                    removed += 1
            return removed
