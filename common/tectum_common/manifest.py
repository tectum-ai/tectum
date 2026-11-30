"""The module manifest (contract section 2)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# No hyphen: a name becomes a database role, a schema and an environment variable.
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
RESERVED_NAMES = frozenset({"core"})


def db_name_for(module: str) -> str:
    """Name of the module's database role and schema (contract section 6)."""
    return f"tectum_{module}"


def secret_env_name(module: str) -> str:
    """Name of the .env variable holding the module's secret."""
    return f"TECTUM_SECRET_{module.upper()}"
CAPABILITIES = frozenset({"cpu", "gpu"})
MAX_ENDPOINTS = 32


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Manifest:
    name: str
    version: str
    port: int | None
    capabilities: tuple[str, ...] = ("cpu",)
    needs: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    config_schema: dict[str, Any] = field(default_factory=dict)
    schema: str | None = None
    # Optional and free-form: ports the module serves besides its HTTP port, for people
    # and for pulse to show. e.g. {"name": "syslog", "protocol": "udp", "port": 5140}.
    endpoints: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not NAME_RE.match(self.name):
            raise ManifestError("manifest.name must match [a-z][a-z0-9_]{0,31}")
        if not isinstance(self.version, str) or not self.version:
            raise ManifestError("manifest.version must be a non-empty string")
        if self.port is not None and (
            isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= 65535
        ):
            raise ManifestError("manifest.port must be an integer 1-65535, or null for a portless worker")
        for key in ("capabilities", "needs", "tools"):
            value = getattr(self, key)
            if isinstance(value, str) or not all(isinstance(v, str) for v in value):
                raise ManifestError(f"manifest.{key} must be a list of strings")
            object.__setattr__(self, key, tuple(value))
        unknown = set(self.capabilities) - CAPABILITIES
        if unknown:
            raise ManifestError(f"manifest.capabilities has unknown values: {sorted(unknown)}")
        if not isinstance(self.config_schema, dict):
            raise ManifestError("manifest.config_schema must be an object")
        if self.schema is not None and not isinstance(self.schema, str):
            raise ManifestError("manifest.schema must be a string")
        endpoints = self.endpoints
        if isinstance(endpoints, (str, bytes, dict)) or not isinstance(endpoints, (list, tuple)) \
                or not all(isinstance(e, dict) for e in endpoints):
            raise ManifestError("manifest.endpoints must be a list of objects")
        if len(endpoints) > MAX_ENDPOINTS:
            raise ManifestError(f"manifest.endpoints holds at most {MAX_ENDPOINTS} entries")
        object.__setattr__(self, "endpoints", tuple(dict(e) for e in endpoints))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "port": self.port,
            "capabilities": list(self.capabilities),
            "needs": list(self.needs),
            "tools": list(self.tools),
            "config_schema": self.config_schema,
            "schema": self.schema,
            "endpoints": [dict(e) for e in self.endpoints],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Manifest":
        if not isinstance(data, dict):
            raise ManifestError("manifest must be an object")
        missing = [k for k in ("name", "version") if k not in data]
        if missing:
            raise ManifestError(f"manifest is missing: {missing}")
        try:
            return cls(
                name=data["name"],
                version=data["version"],
                port=data.get("port"),
                capabilities=data.get("capabilities") or ("cpu",),
                needs=data.get("needs") or (),
                tools=data.get("tools") or (),
                config_schema=data.get("config_schema") or {},
                schema=data.get("schema"),
                endpoints=data.get("endpoints") or (),
            )
        except TypeError as exc:
            raise ManifestError(f"manifest is malformed: {exc}") from None
