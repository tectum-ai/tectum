"""The service registry.

Memory is the source of truth while core runs, so heartbeats and listings work
when the database is down. Records are written through to core.services by the
keeper loop and read back after a core restart.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from tectum_common.manifest import Manifest


@dataclass
class ServiceRecord:
    name: str
    instance: str
    url: str | None
    version: str
    capabilities: list[str]
    manifest: dict[str, Any]
    health: dict[str, Any] = field(default_factory=dict)
    first_seen: float = 0.0
    last_seen: float = 0.0

    @property
    def key(self) -> tuple[str, str]:
        return (self.name, self.instance)


class Registry:
    def __init__(
        self,
        *,
        heartbeat_interval_s: float = 30.0,
        down_after_missed: int = 3,
        forget_after_s: float = 86400.0,
        forget_replaced_after_s: float = 86400.0,
        clock: Callable[[], float] = time.time,
    ):
        self.heartbeat_interval_s = heartbeat_interval_s
        self.down_after_missed = down_after_missed
        self.forget_after_s = forget_after_s
        self.forget_replaced_after_s = forget_replaced_after_s
        self._clock = clock
        self._records: dict[tuple[str, str], ServiceRecord] = {}
        self._dirty: set[tuple[str, str]] = set()

    def __len__(self) -> int:
        return len(self._records)

    def heartbeat(
        self, manifest: Manifest, health: dict[str, Any], *, instance: str, url: str | None
    ) -> ServiceRecord:
        now = self._clock()
        key = (manifest.name, instance)
        existing = self._records.get(key)
        record = ServiceRecord(
            name=manifest.name,
            instance=instance,
            url=url,
            version=manifest.version,
            capabilities=list(manifest.capabilities),
            manifest=manifest.to_dict(),
            health=health,
            first_seen=existing.first_seen if existing else now,
            last_seen=now,
        )
        self._records[key] = record
        self._dirty.add(key)
        return record

    def status(self, record: ServiceRecord) -> str:
        """down | unhealthy | degraded | up. Down after `down_after_missed` missed heartbeats."""
        age = self._clock() - record.last_seen
        if age > self.heartbeat_interval_s * self.down_after_missed:
            return "down"
        if record.health.get("ok") is False:
            return "unhealthy"
        if record.health.get("degraded"):
            return "degraded"
        return "up"

    def describe(self, record: ServiceRecord) -> dict[str, Any]:
        return {
            "name": record.name,
            "instance": record.instance,
            "url": record.url,
            "version": record.version,
            "capabilities": record.capabilities,
            "status": self.status(record),
            "health": record.health,
            "manifest": record.manifest,
            "endpoints": record.manifest.get("endpoints") or [],
            "first_seen": record.first_seen,
            "last_seen": record.last_seen,
            "age_s": round(max(0.0, self._clock() - record.last_seen), 1),
        }

    def rev(self) -> str:
        """Changes whenever what a reader would act on changes: an instance appears or goes,
        its status, address or version changes, or its tools do."""
        digest = hashlib.sha256()
        for record in sorted(self._records.values(), key=lambda r: r.key):
            tools = record.manifest.get("tools") or []
            digest.update(repr((record.name, record.instance, record.url, record.version,
                                self.status(record), tuple(tools))).encode())
        return digest.hexdigest()[:12]

    def list(self, name: str | None = None) -> list[dict[str, Any]]:
        records = sorted(self._records.values(), key=lambda r: r.key)
        return [self.describe(r) for r in records if name is None or r.name == name]

    # -- persistence hooks used by the keeper loop -------------------------------

    def take_dirty(self) -> list[ServiceRecord]:
        keys, self._dirty = self._dirty, set()
        return [self._records[k] for k in keys if k in self._records]

    def mark_dirty(self, records: Iterable[ServiceRecord]) -> None:
        self._dirty.update(r.key for r in records if r.key in self._records)

    def load(self, records: Iterable[ServiceRecord]) -> int:
        """Merge rows read from the database; anything already heard from wins."""
        added = 0
        for record in records:
            current = self._records.get(record.key)
            if current is None:
                self._records[record.key] = record
                added += 1
            elif record.first_seen and record.first_seen < current.first_seen:
                current.first_seen = record.first_seen
        return added

    def replaced(self, record: ServiceRecord) -> bool:
        """A down instance whose place a live one has taken: same module, same address
        (both null for a portless worker), heard from at or after it. This is what a
        restarted container leaves behind under its old instance name."""
        if self.status(record) != "down":
            return False
        return any(
            other.name == record.name and other.key != record.key and other.url == record.url
            and other.last_seen >= record.last_seen and self.status(other) != "down"
            for other in self._records.values()
        )

    def prune(self) -> list[tuple[str, str]]:
        """Forget instances silent for longer than forget_after_s, and replaced instances
        silent for longer than forget_replaced_after_s. An instance that is up, degraded or
        unhealthy is still heartbeating and is never forgotten. Returns the keys dropped."""
        now = self._clock()
        cutoff = now - self.forget_after_s
        replaced_cutoff = now - self.forget_replaced_after_s
        gone = [
            k for k, r in self._records.items()
            if self.status(r) == "down"
            and (r.last_seen < cutoff or (r.last_seen < replaced_cutoff and self.replaced(r)))
        ]
        for key in gone:
            del self._records[key]
            self._dirty.discard(key)
        return gone
