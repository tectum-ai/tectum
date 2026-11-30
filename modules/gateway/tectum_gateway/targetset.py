"""The live set of targets and their tools.

Two sources:
- **modules**, read from core's registry. A module with tools and at least one
  instance that is up appears by itself and goes away when it goes down.
- **external** entries from `gateway.external` in tectum.yaml.

A module wins a name clash with an external entry. Tool lists are re-read on a
timer and whenever a module's manifest changes; when the visible tool set
changes at all, `on_change` fires (the MCP server turns that into
notifications/tools/list_changed).

Nothing here raises on a backend problem. A target whose tools cannot be listed
keeps the list it had; if core cannot be reached the module set stays as it was.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .connectors import Target, TargetError, ToolSpec, qualify, split_qualified
from .settings import NAME_RE, ExternalSpec

log = logging.getLogger("tectum.gateway.targets")

LIVE_STATUSES = ("up", "degraded")


@dataclass
class Entry:
    target: Target
    source: str                      # "module" | "external"
    signature: Any                   # what, if it changes, means "build the target again"
    tools: list[ToolSpec] = field(default_factory=list)
    listed_at: float | None = None   # monotonic time of the last successful tools/list
    error: str | None = None         # why the last tools/list failed


class TargetSet:
    def __init__(
        self,
        *,
        make_module: Callable[[str, str], Target],
        make_external: Callable[[ExternalSpec], Target],
        on_change: Callable[[], None] | None = None,
        on_remove: Callable[[str], None] | None = None,
        skip: frozenset[str] = frozenset({"core", "gateway"}),
        clock: Callable[[], float] = time.monotonic,
    ):
        self._make_module = make_module
        self._make_external = make_external
        self._on_change = on_change
        self._on_remove = on_remove
        self._skip = skip
        self._clock = clock
        self.entries: dict[str, Entry] = {}
        self._externals: tuple[ExternalSpec, ...] = ()
        self.problems: dict[str, str] = {}   # external name -> why it could not be built
        self._fingerprint = self.fingerprint()

    # -- lookup --------------------------------------------------------------------

    def tools(self) -> list[tuple[str, str, ToolSpec]]:
        """(target, qualified name, spec) for every visible tool, in a stable order."""
        return [
            (name, qualify(name, tool.name), tool)
            for name in sorted(self.entries)
            for tool in self.entries[name].tools
        ]

    def find(self, qualified: str) -> tuple[Entry, str] | None:
        target, tool = split_qualified(qualified)
        entry = self.entries.get(target)
        if entry is None or not tool or all(t.name != tool for t in entry.tools):
            return None
        return entry, tool

    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for name in sorted(getattr(self, "entries", {})):
            for tool in self.entries[name].tools:
                digest.update(f"{name}\0{tool.fingerprint()}\0".encode())
        return digest.hexdigest()

    # -- membership ----------------------------------------------------------------

    @staticmethod
    def live_modules(services: list[dict[str, Any]]) -> dict[str, tuple[str, Any]]:
        """{module: (url, signature)} for modules worth fronting, from core's registry reply."""
        live: dict[str, tuple[str, Any]] = {}
        for svc in sorted(services, key=lambda s: (str(s.get("name")), str(s.get("instance")))):
            name, url = svc.get("name"), svc.get("url")
            manifest = svc.get("manifest") if isinstance(svc.get("manifest"), dict) else {}
            if not isinstance(name, str) or not NAME_RE.match(name) or name in live:
                continue
            if svc.get("status") not in LIVE_STATUSES or not isinstance(url, str) or not url:
                continue
            tools = manifest.get("tools") or []
            if not tools:
                continue
            live[name] = (url.rstrip("/"), (url, svc.get("version"), tuple(tools)))
        return live

    async def _drop(self, name: str) -> None:
        entry = self.entries.pop(name, None)
        if entry is None:
            return
        try:
            await entry.target.close()
        except Exception:  # noqa: BLE001
            pass
        if self._on_remove is not None:
            self._on_remove(name)
        log.info("target removed", extra={"target": name, "source": entry.source})

    async def sync_modules(self, services: list[dict[str, Any]]) -> None:
        live = {n: v for n, v in self.live_modules(services).items() if n not in self._skip}
        for name in [n for n, e in self.entries.items() if e.source == "module" and n not in live]:
            await self._drop(name)
        for name, (url, signature) in live.items():
            current = self.entries.get(name)
            if current is not None and current.source == "module" and current.signature == signature:
                continue
            if current is not None:
                await self._drop(name)  # changed module, or an external entry it now shadows
            self.entries[name] = Entry(self._make_module(name, url), "module", signature)
            log.info("target added", extra={"target": name, "source": "module"})
        await self._place_externals()

    async def sync_externals(self, specs: tuple[ExternalSpec, ...]) -> None:
        self._externals = specs
        await self._place_externals()

    async def _place_externals(self) -> None:
        wanted = {s.name: s for s in self._externals}
        self.problems = {n: p for n, p in self.problems.items() if n in wanted}
        for name in [n for n, e in self.entries.items() if e.source == "external" and n not in wanted]:
            await self._drop(name)
        for name, spec in wanted.items():
            current = self.entries.get(name)
            if current is not None and current.source == "module":
                self.problems[name] = "a module of the same name is registered; the module wins"
                continue
            if current is not None and current.signature == spec:
                continue
            if current is not None:
                await self._drop(name)
            try:
                target = self._make_external(spec)
            except Exception as exc:  # noqa: BLE001 - a bad entry must not stop the others
                self.problems[name] = f"not usable: {exc}"[:300]
                continue
            self.problems.pop(name, None)
            self.entries[name] = Entry(target, "external", spec)
            log.info("target added", extra={"target": name, "source": "external", "kind": target.kind})

    # -- tools ---------------------------------------------------------------------

    async def refresh_tools(self, max_age_s: float, *, force: bool = False) -> None:
        """Re-list tools for targets never listed, or listed longer ago than max_age_s."""
        now = self._clock()
        for name, entry in list(self.entries.items()):
            if not force and entry.listed_at is not None and now - entry.listed_at < max_age_s:
                continue
            try:
                tools = await entry.target.list_tools()
            except TargetError as exc:
                if entry.error != exc.kind:
                    log.warning("could not list tools", extra={"target": name, "kind": exc.kind})
                entry.error = exc.kind
                continue
            except Exception as exc:  # noqa: BLE001 - a target bug must not stop the loop
                log.warning("could not list tools", extra={"target": name, "error": type(exc).__name__})
                entry.error = type(exc).__name__
                continue
            seen: set[str] = set()
            entry.tools = [t for t in tools if t.name and not (t.name in seen or seen.add(t.name))]
            entry.listed_at = self._clock()
            entry.error = None

    def announce_if_changed(self) -> bool:
        current = self.fingerprint()
        if current == self._fingerprint:
            return False
        self._fingerprint = current
        log.info("tool set changed", extra={"targets": len(self.entries), "tools": len(self.tools())})
        if self._on_change is not None:
            self._on_change()
        return True

    async def close(self) -> None:
        for name in list(self.entries):
            entry = self.entries.pop(name)
            try:
                await entry.target.close()
            except Exception:  # noqa: BLE001
                pass

    def describe(self) -> dict[str, Any]:
        now = self._clock()
        return {
            name: {
                "source": e.source,
                **e.target.describe(),
                "tools": len(e.tools),
                "listed_s_ago": None if e.listed_at is None else round(now - e.listed_at, 1),
                "error": e.error,
            }
            for name, e in sorted(self.entries.items())
        }
