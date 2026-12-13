"""Persist logical routing separately from the physical account credentials."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from uuid import uuid4

from fastapi import HTTPException

from muse_connect.compat.schema import digest
from muse_connect.config import Settings
from muse_connect.models import IM_CHANNELS
from muse_connect.store import StateStore

PRIMARY = "default"
_KEY = "console:account_routing:v1"


@dataclass(frozen=True)
class Destinations:
    service: str = PRIMARY
    channels: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)

    def channel(self, name: str) -> str:
        return self.channels.get(name, self.service)

    def api(self, owner: str) -> str:
        return self.keys.get(owner, self.service)

    def targets(self) -> set[str]:
        return {self.service, *self.channels.values(), *self.keys.values()}

    def im_accounts(self) -> list[str]:
        return list(dict.fromkeys(self.channel(ch.value) for ch in IM_CHANNELS))


class Routing:
    def __init__(self, settings: Settings, store: StateStore):
        self.settings = settings
        self.store = store
        self.current = Destinations()
        self._slots: dict[str, str] = {}
        self._positions: dict[str, int] = {}
        self._revision = uuid4().hex

    def _sync_keys(self) -> None:
        # Use the same owner identity as /v1. A slot is safe for the console and
        # only valid for the current key set; a replacement never inherits a binding.
        keys = self.settings.api_keys.replace(",", " ").split()
        positions: dict[str, int] = {}
        for i, key in enumerate(keys, 1):
            if key != self.settings.admin_token:
                positions.setdefault(digest(key), i)
        if positions != self._positions:
            self._positions = positions
            self._slots = {owner: uuid4().hex for owner in positions}
            self._revision = uuid4().hex

    async def load(self) -> None:
        self._sync_keys()
        raw = await self.store.get_kv(_KEY)
        if raw:
            self.current = Destinations(**json.loads(raw))
            await self.prune()

    async def prune(self) -> None:
        self._sync_keys()
        routes = self.current
        keep = {owner: key for owner, key in routes.keys.items() if owner in self._slots}
        if keep != routes.keys:
            await self.save(Destinations(routes.service, routes.channels, keep))

    def view(self) -> dict:
        self._sync_keys()
        rules = self.current
        return {
            "revision": self._revision,
            "service": rules.service,
            "channels": rules.channels,
            "keys": [
                {"id": slot, "position": self._positions[owner], "account": rules.keys.get(owner)}
                for owner, slot in self._slots.items()
            ],
        }

    def change(self, body: dict, known: set[str]) -> Destinations:
        self._sync_keys()
        if body.get("revision") != self._revision:
            raise HTTPException(409, "账号分配或密钥列表已变化，请重新加载。")
        if set(body) - {"revision", "service", "channels", "keys"}:
            raise HTTPException(400, "请检查账号分配字段。")

        def target(value: object) -> str:
            if not isinstance(value, str) or value not in known:
                raise HTTPException(400, "请选择已保存的 Muse 账号。")
            return value

        def apply(current: dict[str, str], name: str, ids: dict[str, str]) -> dict[str, str]:
            values = body.get(name, {})
            if not isinstance(values, dict) or values.keys() - ids.keys():
                raise HTTPException(400, "渠道或密钥不存在，请重新加载。")
            result = current.copy()
            for slot, selected in values.items():
                if selected is None:
                    result.pop(ids[slot], None)
                else:
                    result[ids[slot]] = target(selected)
            return result

        current = self.current
        return Destinations(
            target(body.get("service", current.service)),
            apply(current.channels, "channels", {c.value: c.value for c in IM_CHANNELS}),
            apply(current.keys, "keys", {slot: owner for owner, slot in self._slots.items()}),
        )

    async def save(self, routes: Destinations) -> None:
        await self.store.set_kv(
            _KEY,
            json.dumps(
                {
                    "service": routes.service,
                    "channels": routes.channels,
                    "keys": routes.keys,
                }
            ),
        )
        self.current = routes
        self._revision = uuid4().hex
