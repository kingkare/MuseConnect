"""Workspace context, durable session records, and ACP-owned Muse threads."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from muse_connect.models import AcpRemoteThread, Attachment, AttachmentKind, utc_now

if TYPE_CHECKING:
    from muse_connect.acp.security import SecurityPolicy
    from muse_connect.acp.transport import AcpMuseTransport

log = logging.getLogger(__name__)

INSTRUCTION_FILE_BYTES = 16 * 1024
INSTRUCTION_TOTAL_BYTES = 32 * 1024
RESOURCE_FILE_BYTES = 16 * 1024
HISTORY_TURNS = 12
HISTORY_ENTRY_CHARS = 2_000
HANDOFF_CHARS = 12_000
SESSION_RETENTION = timedelta(days=30)
SESSION_LIMIT = 200
THREAD_IDLE_AGE = timedelta(minutes=10)
DEFAULT_COMPACT_THRESHOLD = 240_000

SessionMode = Literal["local_coding", "cloud_muse"]
_INSTRUCTION_NAMES = ("AGENTS.md", "CLAUDE.md", "MUSE.md")
_AT_FILE = re.compile(r"""(?<![\w@/])@(?:"([^"\r\n]+)"|'([^'\r\n]+)'|([^\s<>"'()`]+))""")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _truncate_utf8(text: str, limit: int) -> str:
    return text.encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")


def _read_text(path: Path, limit: int, *, replace_errors: bool = False) -> tuple[str, bool]:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    truncated = len(data) > limit
    if b"\0" in data:
        raise ValueError("Binary file")
    text = data[:limit].decode(
        "utf-8-sig", errors="replace" if replace_errors or truncated else "strict"
    )
    return _truncate_utf8(text, limit), truncated


def load_project_instructions(workspace_root: Path) -> tuple[str, list[str]]:
    """Load global instructions, then project instructions from broad to specific."""
    workspace = workspace_root.resolve()
    root = next((p for p in (workspace, *workspace.parents) if (p / ".git").exists()), workspace)
    directories = (workspace, *workspace.parents)
    candidates = [(Path.home() / ".museai-acp" / "AGENTS.md", None)]
    candidates.extend(
        (directory / name, root)
        for directory in reversed(directories[: directories.index(root) + 1])
        for name in _INSTRUCTION_NAMES
    )
    chunks: list[str] = []
    loaded: list[str] = []
    seen: set[Path] = set()
    remaining = INSTRUCTION_TOTAL_BYTES
    for candidate, project_root in candidates:
        try:
            path = candidate.resolve(strict=True)
            if (
                path in seen
                or not path.is_file()
                or (project_root is not None and not path.is_relative_to(project_root))
            ):
                continue
            text, _ = _read_text(path, INSTRUCTION_FILE_BYTES, replace_errors=True)
        except (OSError, RuntimeError, ValueError):
            continue
        seen.add(path)
        if not text.strip():
            continue
        header = ("\n\n" if chunks else "") + f"## {path}\n"
        budget = remaining - len(header.encode("utf-8"))
        if budget <= 0:
            break
        body = _truncate_utf8(text.strip(), budget)
        if not body:
            break
        chunks.append(header + body)
        loaded.append(str(path))
        remaining -= len(chunks[-1].encode("utf-8"))
    return "".join(chunks), loaded


def _resource_path(uri: str) -> str | None:
    if not uri:
        return None
    if re.match(r"^[A-Za-z]:[\\/]", uri):
        return uri
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if not parts.scheme and not parts.netloc:
        return uri
    if parts.scheme != "file" or parts.netloc.lower() not in {"", "localhost"}:
        return None
    path = unquote(parts.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path or None


def expand_prompt_blocks(
    prompt_blocks: Sequence[Any], workspace_root: Path, policy: SecurityPolicy
) -> str:
    """Inline ACP text resources and workspace file references, without fetching URLs."""
    root = workspace_root.resolve()
    files: set[Path] = set()

    def file_section(uri: str) -> str:
        raw = _resource_path(uri)
        if raw is None:
            return ""
        try:
            candidate = Path(os.path.abspath(root / raw))
            if not candidate.is_relative_to(root):
                return ""
            path = policy.resolve_path(str(candidate))
            # Editor context is scoped to this workspace, including when tools may
            # be explicitly configured to accept paths outside it.
            if not path.is_relative_to(root) or not path.is_file() or path in files:
                return ""
            text, clipped = _read_text(path, RESOURCE_FILE_BYTES)
        except (OSError, RuntimeError, ValueError):
            return ""
        files.add(path)
        name = path.relative_to(root).as_posix()
        suffix = "\n[File excerpt truncated.]" if clipped else ""
        return f"\n[File {name}]\n{text}{suffix}\n[/File]"

    parts: list[str] = []
    mentions: list[str] = []
    for block in prompt_blocks:
        item = block if isinstance(block, dict) else block.model_dump()
        match item.get("type"):
            case "text":
                text = item.get("text") or ""
                parts.append(text)
                mentions.extend(
                    next(value for value in m.groups() if value) for m in _AT_FILE.finditer(text)
                )
            case "resource":
                resource = item.get("resource") or {}
                uri = resource.get("uri") or ""
                if isinstance(resource.get("text"), str):
                    original = resource["text"]
                    excerpt = _truncate_utf8(original, RESOURCE_FILE_BYTES)
                    suffix = "\n[Resource excerpt truncated.]" if excerpt != original else ""
                    parts.append(f"[Resource {uri}]\n{excerpt}{suffix}\n[/Resource]")
                else:
                    parts.append(f"[Resource {uri}]" + file_section(uri))
            case "resource_link":
                uri = item.get("uri") or ""
                name = item.get("name") or uri
                parts.append(f"[Reference {name}: {uri}]" + file_section(uri))
            case "image" | "audio":
                parts.append(f"[{item['type'].capitalize()} attachment]")
    parts.extend(section for raw in mentions if (section := file_section(raw)))
    return "\n\n".join(part for part in parts if part)


def extract_prompt_attachments(prompt_blocks: Sequence[Any]) -> list[Attachment]:
    """Extract binary image/file attachments from ACP prompt content blocks."""
    attachments: list[Attachment] = []
    for index, block in enumerate(prompt_blocks, 1):
        item = block if isinstance(block, dict) else block.model_dump()
        kind = item.get("type")
        if kind == "image":
            data = item.get("data")
            if not isinstance(data, str) or not data.strip():
                continue
            mime = str(item.get("mimeType") or item.get("mime_type") or "image/png").strip()
            ext = mimetypes.guess_extension(mime) or ".png"
            uri = str(item.get("uri") or "")
            name = PurePosixPath(unquote(urlsplit(uri).path)).name if uri else f"image-{index}{ext}"
            attachments.append(
                Attachment(
                    kind=AttachmentKind.IMAGE,
                    filename=name or f"image-{index}{ext}",
                    mime_type=mime,
                    data_b64=data.strip(),
                )
            )
        elif kind == "resource":
            resource = item.get("resource") or {}
            blob = resource.get("blob")
            if not isinstance(blob, str) or not blob.strip():
                continue
            mime = str(
                resource.get("mimeType") or resource.get("mime_type") or "application/octet-stream"
            ).strip()
            uri = str(resource.get("uri") or "")
            name = PurePosixPath(unquote(urlsplit(uri).path)).name if uri else ""
            if not name:
                ext = mimetypes.guess_extension(mime) or ".bin"
                name = f"resource-{index}{ext}"
            att_kind = {
                "image": AttachmentKind.IMAGE,
                "video": AttachmentKind.VIDEO,
                "audio": AttachmentKind.AUDIO,
            }.get(mime.partition("/")[0], AttachmentKind.FILE)
            attachments.append(
                Attachment(
                    kind=att_kind,
                    filename=name,
                    mime_type=mime,
                    data_b64=blob.strip(),
                )
            )
    return attachments


class HistoryTurn(BaseModel):
    user: str = ""
    assistant: str = ""


class AcpSessionRecord(BaseModel):
    session_id: str
    muse_thread_id: str
    cwd: str
    title: str
    mode: SessionMode = "local_coding"
    approval_mode: Literal["ask", "read_only", "auto"] = "ask"
    created_at: AwareDatetime = Field(default_factory=utc_now)
    updated_at: AwareDatetime = Field(default_factory=utc_now)
    turn_count: int = 0
    char_count: int = 0
    history_preview: list[HistoryTurn] = Field(default_factory=list)
    handoff: str = ""
    handoff_pending: bool = False
    plan: list[dict[str, Any]] = Field(default_factory=list)
    transport_scope: str = "local"


def _atomic_json(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class AcpSessionStore:
    def __init__(self, data_dir: Path | None = None) -> None:
        self.directory = (data_dir or Path.home() / ".muse-connect") / "acp_sessions"

    def _path(self, session_id: str) -> Path:
        if not _SESSION_ID.fullmatch(session_id):
            raise ValueError("Invalid ACP session ID")
        return self.directory / f"{session_id}.json"

    def _read(self, path: Path) -> AcpSessionRecord | None:
        try:
            record = AcpSessionRecord.model_validate_json(path.read_bytes())
        except (FileNotFoundError, ValidationError):
            return None
        return record if record.session_id == path.stem else None

    def save(self, record: AcpSessionRecord) -> None:
        path = self._path(record.session_id)
        preview = [
            HistoryTurn(
                user=t.user[:HISTORY_ENTRY_CHARS], assistant=t.assistant[:HISTORY_ENTRY_CHARS]
            )
            for t in record.history_preview[-HISTORY_TURNS:]
        ]
        snapshot = record.model_copy(
            update={"history_preview": preview, "handoff": record.handoff[:HANDOFF_CHARS]}
        )
        _atomic_json(path, snapshot.model_dump_json())
        self.prune()

    def load(self, session_id: str) -> AcpSessionRecord | None:
        try:
            record = self._read(self._path(session_id))
        except ValueError:
            return None
        if record is None or record.updated_at < utc_now() - SESSION_RETENTION:
            return None
        return record

    def list_sessions(self, cwd: str | Path | None = None) -> list[AcpSessionRecord]:
        records = self.prune()
        if cwd is None:
            return records
        root = Path(cwd).resolve()
        return [record for record in records if Path(record.cwd) == root]

    def delete(self, session_id: str) -> bool:
        if not _SESSION_ID.fullmatch(session_id):
            return False
        try:
            self._path(session_id).unlink()
        except FileNotFoundError:
            return False
        return True

    def prune(self) -> list[AcpSessionRecord]:
        cutoff = utc_now() - SESSION_RETENTION
        recent: list[AcpSessionRecord] = []
        for path in self.directory.glob("*.json"):
            record = self._read(path)
            if record is None:
                continue
            if record.updated_at < cutoff:
                path.unlink(missing_ok=True)
            else:
                recent.append(record)
        recent.sort(key=lambda record: record.updated_at, reverse=True)
        for record in recent[SESSION_LIMIT:]:
            self.delete(record.session_id)
        return recent[:SESSION_LIMIT]


@contextmanager
def _registry_lock(path: Path) -> Iterator[None]:
    """Serialize the ledger's read-modify-write across independent ACP processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class AcpThreadRegistry:
    """An ownership ledger, partitioned by backend; never infer ownership from titles."""

    def __init__(self, data_dir: Path, scope: str = "local") -> None:
        self.path = data_dir / "acp_threads.json"
        self.scope = scope

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    @contextmanager
    def _change(self) -> Iterator[dict[str, Any]]:
        with _registry_lock(self.path.with_suffix(".lock")):
            ledger = self._read()
            yield ledger.setdefault(self.scope, {})
            _atomic_json(self.path, json.dumps(ledger, ensure_ascii=False))

    def list(self) -> list[AcpRemoteThread]:
        if not self.path.exists():
            return []
        with _registry_lock(self.path.with_suffix(".lock")):
            entries = self._read().get(self.scope, {})
        return [AcpRemoteThread.model_validate(thread) for thread in entries.values()]

    def get(self, thread_id: str) -> AcpRemoteThread | None:
        if not self.path.exists():
            return None
        with _registry_lock(self.path.with_suffix(".lock")):
            thread = self._read().get(self.scope, {}).get(thread_id)
        return AcpRemoteThread.model_validate(thread) if thread is not None else None

    def put(self, thread: AcpRemoteThread) -> None:
        with self._change() as entries:
            entries[thread.session_id] = thread.model_dump(mode="json")

    def touch(self, thread_id: str, *, title: str | None = None, count_turn: bool = False) -> None:
        with self._change() as entries:
            if thread_id in entries:
                entry = entries[thread_id]
                entry["last_used_at"] = utc_now().isoformat()
                if title is not None:
                    entry["title"] = title
                if count_turn:
                    entry["turn_count"] += 1

    def discard(self, thread_id: str) -> None:
        with self._change() as entries:
            entries.pop(thread_id, None)


class WarmThreadPool:
    """Prefill spare side threads and track cleanup candidates by registered ID."""

    def __init__(
        self,
        transport: AcpMuseTransport,
        registry: AcpThreadRegistry,
        *,
        size: int = 1,
        session_store: AcpSessionStore | None = None,
    ) -> None:
        self.transport = transport
        self.registry = registry
        self.session_store = session_store
        self.size = max(0, size)
        self._ready: list[str] = []
        self._active: set[str] = set()
        self._creating: set[asyncio.Task[str]] = set()
        self._fill_task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        if (
            not self._closed
            and len(self._ready) < self.size
            and (self._fill_task is None or self._fill_task.done())
        ):
            self._fill_task = asyncio.create_task(self._fill())

    async def _create(self, title: str) -> str:
        thread_id = await self.transport.create_thread(title)
        if self.registry.get(thread_id) is None:
            self.registry.put(AcpRemoteThread(session_id=thread_id, title=title))
        return thread_id

    async def _fill(self) -> None:
        try:
            while len(self._ready) < self.size and not self._closed:
                self._ready.append(await self._create("ACP · warm"))
        except Exception as exc:
            # A failed prefill must not poison the next real session request.
            log.warning("ACP warm thread creation failed (%s)", type(exc).__name__)

    async def acquire(self, title: str) -> str:
        if self._ready:
            thread_id = self._ready.pop()
        else:
            # Cancellation can abandon a request that Muse has already accepted.
            # Let creation finish recording ownership, even when the caller stops.
            task = asyncio.create_task(self._create(title))
            self._creating.add(task)

            def finished(done: asyncio.Task[str]) -> None:
                self._creating.discard(done)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(finished)
            thread_id = await asyncio.shield(task)
        self.retain(thread_id, title=title)
        self.start()
        return thread_id

    def retain(self, thread_id: str, *, title: str | None = None) -> None:
        self._active.add(thread_id)
        self.registry.touch(thread_id, title=title)

    def release(self, thread_id: str) -> None:
        self._active.discard(thread_id)

    async def _remove(self, thread_id: str) -> bool:
        try:
            if await self.transport.delete_thread(thread_id):
                self.registry.discard(thread_id)
                return True
        except Exception as exc:
            log.warning("ACP thread cleanup failed (%s)", type(exc).__name__)
        return False

    async def clear(self, *, refill: bool = True) -> int:
        if self._fill_task is not None:
            await asyncio.shield(self._fill_task)
        idle, self._ready = self._ready, []
        removed = 0
        for thread_id in idle:
            removed += await self._remove(thread_id)
        if refill:
            self.start()
        return removed

    async def close(self) -> None:
        self._closed = True
        await self.clear(refill=False)
        if self._creating:
            await asyncio.gather(*self._creating, return_exceptions=True)

    async def cleanup_threads(self, all_threads: bool = False, dry_run: bool = False) -> int:
        kept = set(self._active) | set(self._ready)
        if not all_threads and self.session_store is not None:
            kept.update(
                record.muse_thread_id
                for record in self.session_store.list_sessions()
                if record.transport_scope == self.registry.scope
            )
        cutoff = utc_now() - THREAD_IDLE_AGE
        candidates = [
            thread.session_id
            for thread in self.registry.list()
            if thread.session_id not in kept and (all_threads or thread.last_used_at <= cutoff)
        ]
        if dry_run:
            return len(candidates)
        removed = 0
        for thread_id in candidates:
            removed += await self._remove(thread_id)
        return removed


def should_compact(char_count: int, threshold: int = DEFAULT_COMPACT_THRESHOLD) -> bool:
    return threshold > 0 and char_count >= threshold


def build_fallback_handoff(
    history_preview: Sequence[HistoryTurn],
    *,
    plan: Sequence[dict[str, Any]] = (),
    modified_files: Sequence[str] = (),
    previous_handoff: str = "",
) -> str:
    sections = ["Continue from the latest user request. Recheck facts that are absent here."]
    if plan:
        sections.append("\n".join(f"- [{step['status']}] {step['content']}" for step in plan))
    if modified_files:
        sections.append("Modified files: " + ", ".join(modified_files))
    if history_preview:
        sections.append(
            "Recent conversation:\n"
            + "\n\n".join(
                f"User: {turn.user}\nMuse: {turn.assistant}" for turn in history_preview[-4:]
            )
        )
    if previous_handoff:
        sections.append("Earlier handoff:\n" + previous_handoff)
    return "\n\n".join(sections)[:HANDOFF_CHARS]
