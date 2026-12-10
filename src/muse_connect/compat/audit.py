"""Compat audit fields are built from server-owned values, never request bodies."""

from __future__ import annotations

from dataclasses import dataclass, field
from logging import Logger
from time import monotonic
from typing import Any

from muse_connect.compat.schema import Protocol
from muse_connect.config import ApiMode

PUBLIC_MODELS = frozenset({"muse", "muse-side", "muse-main", "muse-ephemeral"})


@dataclass(slots=True)
class RequestAudit:
    protocol: Protocol
    mode: ApiMode
    started: float = field(default_factory=monotonic)
    key: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    authorized: bool = False
    _files: dict[str, dict[str, Any]] = field(default_factory=dict)

    def file(self, file_id: str, size: int, sha256: str) -> None:
        self._files[file_id] = {
            "file_id": file_id,
            "size": size,
            "sha256": sha256[:12],
            "protocol": self.protocol,
        }

    def redacted_metadata(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "conversation_key": self.key[:8],
            "model": self.model if self.model in PUBLIC_MODELS else "自定义模型",
            "mode": self.mode,
            "duration_ms": round((monotonic() - self.started) * 1000),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }
        if self._files:
            data["files"] = list(self._files.values())
        return data


def redacted_log(logger: Logger, level: int, event: str, protocol: Protocol | None = None) -> None:
    """Call with a fixed event description. Do not attach exceptions or request values."""
    if protocol is None:
        logger.log(level, event)
    else:
        logger.log(level, "%s [%s]", event, protocol)
