"""Bridge Muse chat resources to locally served attachments."""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import re
import secrets
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from curl_cffi import CurlError
from muse_cli.gateway import GatewayError, media_path

from muse_connect.models import Attachment, AttachmentKind

_LOG = logging.getLogger(__name__)
_SANDBOX_REF = re.compile(r"sandbox://[^\s)\]\"'>]+")
_UNSAFE_NAME = re.compile(r"[^a-zA-Z0-9._-]+")
_FS_UPLOAD_CHUNK_BYTES = 512 * 1024  # 512 KiB — official HatchGatewayFs chunk size
_FILE_REF_THRESHOLD_BYTES = 10 * 1024 * 1024  # 10 MiB — non-image eager fs.write threshold
_INLINE_CHAT_BUDGET_BYTES = 10 * 1024 * 1024  # keep total inline base64 safely under 16 MiB Noise cap
_MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024  # 100 MiB safety cap for workspace uploads
_FS_WRITE_TIMEOUT_SEC = 120.0
_FS_RENAME_TIMEOUT_SEC = 60.0
_SVG_HEAD_RE = re.compile(r"^(?:<\?xml[^>]*>\s*)?<svg[\s>]", re.IGNORECASE)


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def attachment_resources(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the same resource shapes as muse-cli's event_resources and uploads."""
    payload = _object(event.get("payload"))
    data = _object(payload.get("data"))
    found: dict[str, dict[str, Any]] = {}

    def add(item: Any, kind: str, *, user_upload: bool = False) -> None:
        item = {"path": item} if isinstance(item, str) else _object(item)
        if item.get("missing"):
            return
        ref = item.get("path") or _object(item.get("variants")).get("original")
        if not isinstance(ref, str) or not ref:
            return
        if user_upload and "://" not in ref and not ref.startswith("/media/raw/"):
            ref = "sandbox://" + ref.lstrip("/")
        if not (ref.startswith("sandbox://") or "/media/raw/" in ref):
            return
        try:
            canonical = media_path(ref)
        except ValueError:
            return
        row = found.setdefault(canonical, {"path": ref, "canonical": canonical, "kind": kind})
        mime = item.get("mime") or item.get("mime_type")
        filename = item.get("filename")
        if isinstance(mime, str) and mime:
            row["mime"] = mime
        if isinstance(filename, str) and filename:
            row["filename"] = filename

    for key, value in data.items():
        if isinstance(value, list):
            for item in value:
                add(item, key.rstrip("s"))
        elif isinstance(value, dict):
            add(value, key)
    for source in (event.get("resources"), payload.get("resources")):
        if isinstance(source, list):
            for item in source:
                add(item, "file")
    uploads = _object(payload.get("metadata")).get("attachments")
    if isinstance(uploads, list):
        for item in uploads:
            add(item, "file", user_upload=True)
    for value in (
        payload.get("fallback_text"),
        data.get("fallback_text"),
        payload.get("display_text"),
        payload.get("content"),
    ):
        if isinstance(value, str):
            for ref in _SANDBOX_REF.findall(value):
                add(ref, "file")
    return list(found.values())


def _basename(name: str) -> str:
    return PurePosixPath(name.replace("\\", "/")).name


def _save_media(media_dir: Path, name: str, data: bytes) -> Path:
    """Reserve a fresh name even if several resources share a basename."""
    name = PurePosixPath(_basename(name))
    stem = _UNSAFE_NAME.sub("_", name.stem).strip("._-")[:90] or "download"
    suffix = _UNSAFE_NAME.sub("_", name.suffix)[:16]
    media_dir.mkdir(parents=True, exist_ok=True)
    # The prefix also keeps device names such as CON or NUL safe on Windows.
    with NamedTemporaryFile(
        prefix=f"muse-{stem}-", suffix=suffix, dir=media_dir, delete=False
    ) as file:
        path = Path(file.name)
        try:
            file.write(data)
            file.flush()
        except OSError:
            file.close()
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
    return path.resolve()


def _kind(mime: str, resource_kind: str) -> AttachmentKind:
    if resource_kind == "voice":
        return AttachmentKind.VOICE
    for kind in (AttachmentKind.IMAGE, AttachmentKind.AUDIO, AttachmentKind.VIDEO):
        if mime.startswith(f"{kind.value}/") or resource_kind == kind.value:
            return kind
    return AttachmentKind.FILE


async def extract_attachments_from_event(
    gw: Any,
    event: dict[str, Any],
    media_dir: Path,
    *,
    download: Callable[[str], bytes] | None = None,
) -> list[Attachment]:
    """Download files using the SDK's Noise-tunnel media helper."""
    attachments: list[Attachment] = []
    for resource in attachment_resources(event):
        name = resource.get("filename") or _basename(unquote(resource["canonical"]))
        mime = resource.get("mime") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if not PurePosixPath(_basename(name)).suffix:
            name += mimetypes.guess_extension(mime) or ""
        try:
            data = await asyncio.to_thread(download or gw.download_file, resource["canonical"])
            path = await asyncio.to_thread(_save_media, media_dir, name, data)
        except GatewayError as exc:
            if exc.status == 401:
                raise
            _LOG.warning("Muse media download failed (HTTP %s)", exc.status)
            continue
        except (OSError, CurlError, ValueError) as exc:
            _LOG.warning("Muse media download failed (%s)", type(exc).__name__)
            continue
        attachments.append(
            Attachment(
                kind=_kind(mime, resource["kind"]),
                filename=path.name,
                mime_type=mime,
                local_path=str(path),
                url=f"/api/media/{path.name}",
                size_bytes=len(data),
                source_ref=resource["path"],
            )
        )
    return attachments


def sniff_image_mime(data: bytes) -> str | None:
    """Detect common image MIME types from leading magic bytes."""
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 2 and data[:2] == b"BM":
        return "image/bmp"
    if len(data) >= 5:
        head = data[:256].decode("utf-8", errors="ignore").lstrip()
        if _SVG_HEAD_RE.match(head):
            return "image/svg+xml"
    return None


def _resolve_mime(attachment: Attachment, filename: str, head: bytes = b"") -> str:
    if sniffed := sniff_image_mime(head):
        return sniffed
    declared = (attachment.mime_type or "").partition(";")[0].strip().lower()
    if declared and declared != "application/octet-stream":
        return declared
    guessed = mimetypes.guess_type(filename)[0]
    if guessed:
        return guessed.lower()
    if attachment.kind == AttachmentKind.IMAGE:
        return "image/png"
    return "application/octet-stream"


def _sandbox_workspace_path(ref: str) -> str | None:
    if not _SANDBOX_REF.fullmatch(ref):
        return None
    rel = unquote(ref.removeprefix("sandbox://")).lstrip("/")
    if not rel:
        return None
    segments = rel.split("/")
    if any(seg in ("", ".", "..") or "\\" in seg or "\x00" in seg for seg in segments):
        return None
    return "/".join(segments)


def build_workspace_upload_path(filename: str, counter: int = 0) -> str:
    """Build a safe Muse VM workspace path matching official HatchAttachments layout."""
    name = PurePosixPath(_basename(filename))
    stem = _UNSAFE_NAME.sub("_", name.stem).strip("._-")[:80] or "file"
    suffix = re.sub(r"[^a-zA-Z0-9.]", "_", name.suffix)[:16]
    return f"workspace/user/files/{stem}_{counter}_{secrets.token_hex(3)}{suffix}"


async def _call_gateway_json(
    gw: Any,
    operation: str,
    method: str,
    *,
    body: dict[str, Any],
    timeout: float,
) -> Any:
    if hasattr(gw, "_rpc"):
        return await gw._rpc(
            operation,
            lambda wire: wire.call_json(method, body=body, timeout=timeout),
        )
    return await asyncio.to_thread(gw.call_json, method, body=body, timeout=timeout)


async def upload_workspace_file(
    gw: Any,
    dest_path: str,
    *,
    local_path: Path | None = None,
    raw_bytes: bytes | None = None,
    size_bytes: int | None = None,
) -> str:
    """Upload a file into Muse's personal VM via chunked fs.write (+ staging fs.rename)."""
    if local_path is None and raw_bytes is None:
        raise ValueError("upload_workspace_file requires local_path or raw_bytes")
    if size_bytes is None:
        size_bytes = local_path.stat().st_size if local_path is not None else len(raw_bytes or b"")
    chunks = max(1, (size_bytes + _FS_UPLOAD_CHUNK_BYTES - 1) // _FS_UPLOAD_CHUNK_BYTES)
    staged = chunks > 1
    parent = dest_path.rsplit("/", 1)[0] + "/" if "/" in dest_path else ""
    staging_path = f"{parent}.upload-{uuid4().hex}.part"
    target = staging_path if staged else dest_path

    def _read_slice(offset: int, length: int) -> bytes:
        if raw_bytes is not None:
            return raw_bytes[offset : offset + length]
        assert local_path is not None
        with local_path.open("rb") as fh:
            fh.seek(offset)
            return fh.read(length)

    try:
        if size_bytes == 0:
            await _call_gateway_json(
                gw,
                "上传附件",
                "fs.write",
                body={
                    "path": target,
                    "data_base64": "",
                    "overwrite": True,
                    "append": False,
                    "create_parent": True,
                },
                timeout=_FS_WRITE_TIMEOUT_SEC,
            )
        else:
            offset = 0
            for index in range(chunks):
                chunk = await asyncio.to_thread(_read_slice, offset, _FS_UPLOAD_CHUNK_BYTES)
                if not chunk and index > 0:
                    break
                await _call_gateway_json(
                    gw,
                    "上传附件",
                    "fs.write",
                    body={
                        "path": target,
                        "data_base64": base64.b64encode(chunk).decode("ascii"),
                        "overwrite": index == 0,
                        "append": index != 0,
                        "create_parent": index == 0,
                    },
                    timeout=_FS_WRITE_TIMEOUT_SEC,
                )
                offset += len(chunk)
        if staged:
            await _call_gateway_json(
                gw,
                "完成附件上传",
                "fs.rename",
                body={
                    "source": staging_path,
                    "destination": dest_path,
                    "create_parent": True,
                    "overwrite": True,
                },
                timeout=_FS_RENAME_TIMEOUT_SEC,
            )
    except Exception:
        if staged:
            with suppress(Exception):
                await _call_gateway_json(
                    gw,
                    "清理临时上传文件",
                    "fs.delete",
                    body={"path": staging_path},
                    timeout=15.0,
                )
        raise
    return dest_path


def _fallback_note(attachment: Attachment, name: str, mime: str, reason: str) -> str:
    size = f"，{attachment.size_bytes} 字节" if attachment.size_bytes is not None else ""
    return f"- {name}（{attachment.kind.value}，{mime}{size}）：{reason}"


def _read_file_head(path: Path) -> tuple[int, bytes]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        head = fh.read(256)
    return size, head


async def prepare_outbound_items(
    gw: Any, text: str, attachments: list[Attachment] | None
) -> list[dict[str, Any]]:
    """Build native Muse chat.stream items (text, inline image/file, or fs.write file_ref)."""
    media_items: list[dict[str, Any]] = []
    fallback_lines: list[str] = []
    inline_used = 0

    for index, attachment in enumerate(attachments or ()):
        name = " ".join(_basename(attachment.filename).split()) or "attachment"
        local_path: Path | None = None
        raw_bytes: bytes | None = None
        size: int | None = None
        head = b""

        if attachment.local_path:
            candidate = Path(attachment.local_path)
            try:
                if candidate.is_file():
                    size, head = await asyncio.to_thread(_read_file_head, candidate)
                    local_path = candidate
            except OSError:
                local_path = None

        if local_path is None and attachment.data_b64:
            try:
                raw_bytes = base64.b64decode(attachment.data_b64, validate=True)
            except ValueError:
                raw_bytes = None
            else:
                size = len(raw_bytes)
                head = raw_bytes[:256]

        mime = _resolve_mime(attachment, name, head)
        is_image = attachment.kind == AttachmentKind.IMAGE or mime.startswith("image/")

        if local_path is not None or raw_bytes is not None:
            assert size is not None
            if size > _MAX_UPLOAD_FILE_BYTES:
                fallback_lines.append(
                    _fallback_note(attachment, name, mime, "文件超过 100 MiB 上限，未传输文件内容")
                )
                continue

            fits_inline_budget = inline_used + size <= _INLINE_CHAT_BUDGET_BYTES
            use_inline = fits_inline_budget and (is_image or size < _FILE_REF_THRESHOLD_BYTES)
            if use_inline:
                payload_bytes = (
                    raw_bytes
                    if raw_bytes is not None
                    else await asyncio.to_thread(local_path.read_bytes)  # type: ignore[union-attr]
                )
                media_items.append(
                    {
                        "type": "image" if is_image else "file",
                        "mime_type": mime,
                        "data_base64": base64.b64encode(payload_bytes).decode("ascii"),
                        "filename": name,
                    }
                )
                inline_used += size
            else:
                dest = build_workspace_upload_path(name, counter=index)
                uploaded_path = await upload_workspace_file(
                    gw,
                    dest,
                    local_path=local_path,
                    raw_bytes=raw_bytes,
                    size_bytes=size,
                )
                media_items.append(
                    {
                        "type": "file_ref",
                        "mime_type": mime,
                        "path": uploaded_path,
                        "filename": name,
                    }
                )
            continue

        if workspace_path := _sandbox_workspace_path(attachment.source_ref or ""):
            media_items.append(
                {
                    "type": "file_ref",
                    "mime_type": mime,
                    "path": workspace_path,
                    "filename": name,
                }
            )
            continue

        fallback_lines.append(_fallback_note(attachment, name, mime, "仅提供文件信息，未传输文件内容"))

    composed_text = text
    if fallback_lines:
        composed_text = "\n\n".join(
            part for part in (composed_text, "附件：\n" + "\n".join(fallback_lines)) if part
        )

    items: list[dict[str, Any]] = []
    if composed_text.strip() or not media_items:
        items.append({"type": "text", "text": composed_text})
    items.extend(media_items)
    return items
