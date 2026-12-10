"""Streaming multipart input and protocol-specific file reference expansion."""

from __future__ import annotations

import codecs
import logging
import re
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from pathlib import PurePosixPath
from secrets import token_hex
from tempfile import SpooledTemporaryFile
from typing import Any

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect, Request

from muse_connect.compat.audit import RequestAudit, redacted_log
from muse_connect.compat.files import CompatFiles, FileRecord, Upload
from muse_connect.compat.schema import CompatError, PromptFiles, Protocol, load_json
from muse_connect.config import Settings
from muse_connect.models import utc_now

_LOG = logging.getLogger(__name__)
_MAX_PARTS = 128
_MAX_HEADERS = 8192
_MIME_TYPES = {b"text/plain": "txt", b"text/markdown": "md", b"application/json": "json"}
_EXTENSIONS = {"txt", "md", "json"}
_FILE_FIELDS = (b"system_prompt", b"user_prompt", b"context", b"tools")


def files_disabled() -> CompatError:
    return CompatError("API 文件接口未启用。", 404, "api_files_disabled")


def is_multipart(request: Request) -> bool:
    return (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        == "multipart/form-data"
    )


def _bad_form() -> CompatError:
    return CompatError("请提交有效的 multipart/form-data 表单。", code="invalid_multipart")


def _bad_encoding() -> CompatError:
    return CompatError("文件须为 UTF-8 文本，且不得包含 NUL 字节。", code="invalid_file_encoding")


@dataclass(slots=True)
class Form:
    values: dict[bytes, str] = field(default_factory=dict)
    uploads: dict[bytes, list[Upload]] = field(default_factory=dict)
    ordered: list[Upload] = field(default_factory=list)


class _Part:
    def __init__(self) -> None:
        self.header_name = bytearray()
        self.header_value = bytearray()
        self.header_bytes = 0
        self.headers: dict[bytes, bytes] = {}
        self.name = b""
        self.value = bytearray()
        self.upload: Upload | None = None
        self.decoder = codecs.getincrementaldecoder("utf-8-sig")()
        self.hash = sha256()

    def decoded_file_data(self, data: bytes, *, final: bool = False) -> None:
        try:
            if b"\0" in data:
                raise _bad_encoding()
            normalized = self.decoder.decode(data, final=final).encode("utf-8")
        except UnicodeError:
            raise _bad_encoding() from None
        assert self.upload is not None
        self.upload.stream.write(normalized)
        self.hash.update(normalized)


class _FormParser:
    def __init__(
        self,
        settings: Settings,
        owner: str,
        remaining: int,
        stack: ExitStack,
        *,
        chat: bool,
        request_limit: int,
    ) -> None:
        self.owner = owner
        self.remaining = remaining
        self.stack = stack
        self.max_file_bytes = settings.api_file_max_bytes
        self.ttl = timedelta(hours=settings.api_file_ttl_hours)
        self.file_fields = _FILE_FIELDS if chat else (b"file",)
        self.value_limits = {b"request": request_limit, b"store": 16} if chat else {b"purpose": 256}
        self.form = Form()
        self.part = _Part()
        self.parts = 0
        self.ended = False

    def part_begin(self) -> None:
        self.parts += 1
        if self.parts > _MAX_PARTS:
            raise _bad_form()
        self.part = _Part()

    def _header(self, target: bytearray, data: bytes, start: int, end: int) -> None:
        self.part.header_bytes += end - start
        if self.part.header_bytes > _MAX_HEADERS:
            raise _bad_form()
        target.extend(data[start:end])

    def header_field(self, data: bytes, start: int, end: int) -> None:
        self._header(self.part.header_name, data, start, end)

    def header_value(self, data: bytes, start: int, end: int) -> None:
        self._header(self.part.header_value, data, start, end)

    def header_end(self) -> None:
        part = self.part
        name = bytes(part.header_name).lower()
        if name in part.headers:
            raise _bad_form()
        part.headers[name] = bytes(part.header_value)
        part.header_name.clear()
        part.header_value.clear()

    def headers_finished(self) -> None:
        part = self.part
        disposition, options = parse_options_header(part.headers.get(b"content-disposition"))
        name = options.get(b"name", b"")
        if disposition != b"form-data" or (
            name not in self.file_fields and name not in self.value_limits
        ):
            raise _bad_form()
        part.name = name
        filename = options.get(b"filename")
        if filename is None:
            if name not in self.value_limits or name in self.form.values:
                raise _bad_form()
            return
        if name not in self.file_fields or (name != b"context" and name in self.form.uploads):
            raise _bad_form()
        leaf = re.split(r"[/\\]", filename.decode("utf-8", errors="replace"))[-1]
        suffix = PurePosixPath(leaf).suffix[1:].lower()
        media, _ = parse_options_header(part.headers.get(b"content-type"))
        kind = suffix if suffix else _MIME_TYPES.get(media.lower())
        if kind not in _EXTENSIONS:
            raise CompatError("请选择 .txt、.md 或 .json 文件。", code="unsupported_file_type")
        display = "".join(c if c.isprintable() and c not in "[]" else "_" for c in leaf)
        now = utc_now()
        record = FileRecord(
            id=f"file-{token_hex(12)}",
            owner=self.owner,
            filename=display.strip()[:255] or f"upload.{kind}",
            purpose="user_data",
            kind=kind,
            bytes=0,
            sha256="",
            created_at=now,
            expires_at=now + self.ttl,
        )
        part.upload = Upload(record, self.stack.enter_context(SpooledTemporaryFile(max_size=65536)))

    def part_data(self, data: bytes, start: int, end: int) -> None:
        size = end - start
        part = self.part
        if part.upload is None:
            if len(part.value) + size > self.value_limits[part.name]:
                if part.name == b"request":
                    raise CompatError("request 超过 20 MiB。", 413, "request_too_large")
                raise _bad_form()
            part.value.extend(data[start:end])
            return
        record = part.upload.record
        if record.bytes + size > self.max_file_bytes:
            raise CompatError("上传文件超过单文件大小上限。", 413, "file_too_large")
        if size > self.remaining:
            raise CompatError("上传文件超过当前 API 密钥的文件配额。", 413, "file_quota_exceeded")
        self.remaining -= size
        record.bytes += size
        part.decoded_file_data(data[start:end])

    def part_end(self) -> None:
        part = self.part
        if part.upload is None:
            self.form.values[part.name] = part.value.decode("utf-8")
            return
        part.decoded_file_data(b"", final=True)
        upload = part.upload
        if upload.record.kind == "json":
            try:
                load_json(upload.text())
            except (ValueError, RecursionError):
                raise CompatError("请上传有效的 JSON 文件。", code="invalid_json_file") from None
        now = utc_now()
        upload.record.created_at = now
        upload.record.expires_at = now + self.ttl
        upload.record.sha256 = part.hash.hexdigest()
        self.form.uploads.setdefault(part.name, []).append(upload)
        self.form.ordered.append(upload)

    def end(self) -> None:
        self.ended = True


async def read_form(
    request: Request,
    settings: Settings,
    owner: str,
    remaining: int,
    stack: ExitStack,
    *,
    chat: bool,
    request_limit: int,
    audit: RequestAudit,
) -> Form:
    parser = _FormParser(settings, owner, remaining, stack, chat=chat, request_limit=request_limit)
    try:
        media, options = parse_options_header(request.headers.get("content-type"))
        boundary = options.get(b"boundary", b"")
        if media.lower() != b"multipart/form-data" or not (1 <= len(boundary) <= 70):
            raise _bad_form()
        multipart = MultipartParser(
            boundary,
            {
                f"on_{name}": getattr(parser, name)
                for name in (
                    "part_begin",
                    "header_field",
                    "header_value",
                    "header_end",
                    "headers_finished",
                    "part_data",
                    "part_end",
                    "end",
                )
            },
        )
        # Parser diagnostics can quote individual request bytes. Report the failure by category.
        multipart.logger = logging.Logger(__name__, level=logging.CRITICAL + 1)
        overhead = _MAX_PARTS * (_MAX_HEADERS + 1024)
        limit = settings.api_file_total_bytes + (request_limit if chat else 256) + overhead
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                raise CompatError("上传请求体超过大小上限。", 413, "request_too_large")
            multipart.write(chunk)
        multipart.finalize()
        if not parser.ended:
            raise _bad_form()
    except (MultipartParseError, ValueError, ClientDisconnect):
        redacted_log(_LOG, logging.INFO, "multipart 表单解析失败。", audit.protocol)
        raise _bad_form() from None
    return parser.form


class FileInputs:
    def __init__(
        self, files: CompatFiles, owner: str, audit: RequestAudit, settings: Settings
    ) -> None:
        self.files = files
        self.owner = owner
        self.audit = audit
        self.enabled = settings.api_files_enabled
        self.remaining = settings.api_max_prompt_chars

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise files_disabled()

    def _text(self, record: FileRecord, text: str, *, tools: bool = False) -> str:
        self.audit.file(record.id, record.bytes, record.sha256)
        if not tools:
            text = f"[File: {record.filename}]\n{text}\n[/File]"
        self.remaining -= len(text)
        if self.remaining < 0:
            raise CompatError(
                "文件展开后超过提示词字符上限，请缩小文件或拆分请求。", 413, "request_too_large"
            )
        return text

    async def _load(self, file_id: Any, *, tools: bool = False) -> str:
        self._require_enabled()
        if not isinstance(file_id, str):
            raise CompatError("文件引用须提供 file_id 字符串。", code="invalid_file_reference")
        record, data = await self.files.get(self.owner, file_id, content=True, reference=True)
        if tools and record.kind != "json":
            raise _invalid_tools_file()
        return self._text(record, data.decode("utf-8"), tools=tools)

    async def _parts(self, value: Any, protocol: Protocol) -> Any:
        if not isinstance(value, list):
            return value
        parts = []
        for block in value:
            if isinstance(block, dict):
                kind = block.get("type")
                if protocol == "openai" and kind == "file":
                    data = block.get("file")
                    block = {
                        "type": "text",
                        "text": await self._load(
                            data.get("file_id") if isinstance(data, dict) else None
                        ),
                    }
                elif protocol == "responses" and kind == "input_file":
                    block = {"type": "text", "text": await self._load(block.get("file_id"))}
                elif protocol == "anthropic" and kind == "document":
                    source = block.get("source")
                    if isinstance(source, dict) and source.get("type") == "file":
                        block = {"type": "text", "text": await self._load(source.get("file_id"))}
                elif protocol == "anthropic" and kind == "tool_result":
                    block = {
                        **block,
                        "content": await self._parts(block.get("content", ""), protocol),
                    }
            parts.append(block)
        return parts

    async def apply(
        self, body: dict[str, Any], protocol: Protocol, form: Form | None, *, tools_enabled: bool
    ) -> PromptFiles:
        field = "input" if protocol == "responses" else "messages"
        if isinstance(body.get(field), list):
            for item in body[field]:
                if not isinstance(item, dict):
                    continue
                if "content" in item:
                    item["content"] = await self._parts(item["content"], protocol)
                elif protocol == "responses" and item.get("type") == "function_call_output":
                    item["output"] = await self._parts(item.get("output"), protocol)
        if protocol == "anthropic" and "system" in body:
            body["system"] = await self._parts(body["system"], protocol)

        inline = form.uploads if form is not None else {}
        fields = {"system_prompt": [], "user_prompt": [], "context": [], "tools": []}
        refs = body.get("muse_files")
        if refs is not None:
            self._require_enabled()
            if not isinstance(refs, dict) or refs.keys() - fields.keys():
                raise CompatError(
                    "muse_files 须为包含文件引用的对象。", code="invalid_file_reference"
                )
        for field in fields:
            tools = field == "tools"
            if tools and not tools_enabled:
                continue
            if refs is not None and field in refs:
                ids = refs[field] if field == "context" else [refs[field]]
                if not isinstance(ids, list):
                    raise CompatError(
                        "muse_files.context 须为文件 ID 数组。", code="invalid_file_reference"
                    )
                for file_id in ids:
                    fields[field].append(await self._load(file_id, tools=tools))
            for upload in inline.get(field.encode("ascii"), []):
                if tools and upload.record.kind != "json":
                    raise _invalid_tools_file()
                fields[field].append(self._text(upload.record, upload.text(), tools=tools))
        if fields["tools"]:
            existing = body.get("tools")
            if existing is not None and not isinstance(existing, list):
                raise CompatError("tools 须为数组。", param="tools")
            body["tools"] = list(existing or [])
            for text in fields["tools"]:
                value = load_json(text)
                if not isinstance(value, list):
                    raise _invalid_tools_file()
                body["tools"].extend(value)
        return PromptFiles(
            "\n\n".join(fields["system_prompt"]),
            "\n\n".join(fields["user_prompt"]),
            tuple(fields["context"]),
        )


def _invalid_tools_file() -> CompatError:
    return CompatError("工具文件须为包含 tools 数组的 .json 文件。", code="invalid_tools_file")
