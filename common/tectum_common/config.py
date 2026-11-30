"""Module config (contract section 4): defaults -> core -> environment overrides.

Environment overrides are named TECTUM_<MODULE>__<KEY>[__<SUBKEY>...] and hold a
JSON value (a bare string is taken as a string):

    TECTUM_FETCH__WORKERS=4
    TECTUM_FETCH__SOURCES__RSS=false
"""

from __future__ import annotations

import copy
import json
import logging
import os
from collections.abc import Mapping
from typing import Any

import httpx

log = logging.getLogger("tectum.config")


def deep_merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def env_overrides(module: str, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    prefix = f"TECTUM_{module.upper().replace('-', '_')}__"
    out: dict[str, Any] = {}
    for name in sorted(env):
        if not name.startswith(prefix):
            continue
        path = [p.lower() for p in name[len(prefix):].split("__") if p]
        if not path:
            continue
        raw = env[name]
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        node = out
        for part in path[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = node[part] = {}
            node = nxt
        node[path[-1]] = value
    return out


class ModuleConfig:
    """Holds the effective config. Usable before core has ever answered."""

    def __init__(
        self,
        module: str,
        defaults: Mapping[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ):
        self.module = module
        self._defaults = dict(defaults or {})
        self._env = env_overrides(module, environ)
        self._from_core: dict[str, Any] = {}
        self.from_core = False  # True once core has supplied a section
        # Why core could not supply it, the last time it was asked: shown under `degraded`
        # so that a module running on its defaults says so. None when it could.
        self.problem: str | None = None
        self.value: dict[str, Any] = {}
        self._rebuild()

    def _rebuild(self) -> None:
        self.value = deep_merge(deep_merge(self._defaults, self._from_core), self._env)

    def apply_core(self, section: Mapping[str, Any]) -> bool:
        """Apply core's section. Returns True when the effective config changed."""
        before = self.value
        self._from_core = dict(section)
        self.from_core = True
        self._rebuild()
        return self.value != before

    async def refresh(self, client: httpx.AsyncClient, core_url: str, token: str) -> bool:
        """Re-read from core. Never raises: on any failure the current config stays."""
        try:
            resp = await client.get(
                f"{core_url.rstrip('/')}/config/{self.module}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code != 200:
                try:
                    said = str(resp.json().get("detail") or "")
                except ValueError:
                    said = ""
                self.problem = f"core answered {resp.status_code}" + (f": {said}" if said else "")
                log.error("config not available from core; running on "
                          + ("the last copy" if self.from_core else "defaults"),
                          extra={"status": resp.status_code, "reason": said[:200]})
                return False
            section = resp.json().get("config")
            if not isinstance(section, dict):
                return False
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("config fetch failed", extra={"error": type(exc).__name__})
            return False
        self.problem = None
        return self.apply_core(section)

    def get(self, key: str, default: Any = None) -> Any:
        return self.value.get(key, default)
