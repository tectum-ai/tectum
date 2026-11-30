"""Settings for the sense module.

``Env``: process settings read once (where the UDP socket binds, queue and pool
sizes: they shape the process and cannot change while it runs). ``SenseConfig``:
the ``sense:`` section of tectum.yaml, served by core and re-read while running.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field
from tectum_common.config import ModuleConfig
from tectum_common.siteconfig import require_secret
from tectum_common.settings import env_int

from . import MODULE

log = logging.getLogger("tectum.sense.config")

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class SenseConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    retention_days: float = Field(
        default=30.0, ge=0, description="Events older than this are deleted. 0 = keep everything."
    )
    max_message_chars: int = Field(default=2048, ge=64, le=65535, description="Stored message cap.")
    vendor_parsers: list[str] = Field(
        default_factory=lambda: ["unifi"],
        description="Vendor parsers applied after the generic one. [] turns them all off.",
    )
    allowed_sources: list[str] = Field(
        default_factory=list,
        description="Networks (CIDR) allowed to send syslog. Empty = anyone who can reach the port.",
    )
    batch_size: int = Field(default=200, ge=1, le=2000, description="Events written per insert.")
    batch_wait_ms: int = Field(default=200, ge=0, le=5000,
                               description="Longest a worker waits to fill a batch.")
    query_limit_max: int = Field(default=500, ge=1, le=5000)


DEFAULTS: dict[str, Any] = SenseConfig().model_dump()


class ConfigView:
    """Typed view of tectum_common's ModuleConfig; keeps the last good version."""

    def __init__(self, source: ModuleConfig) -> None:
        self.source = source
        self.error: str | None = None
        self._seen: Any = None
        self._current = SenseConfig()
        self()

    def __call__(self) -> SenseConfig:
        raw = self.source.value
        if raw is not self._seen:
            self._seen = raw
            try:
                self._current = SenseConfig.model_validate(raw)
                self.error = None
            except ValueError as exc:
                self.error = str(exc).replace("\n", " ")[:300]
                log.error("invalid sense config; keeping the previous one",
                          extra={"reason": self.error})
        return self._current


def config_view(environ: Mapping[str, str] | None = None) -> ConfigView:
    return ConfigView(ModuleConfig(MODULE, DEFAULTS, environ))


@dataclass(frozen=True)
class Env:
    port: int = 4750
    syslog_host: str = "0.0.0.0"   # inside the container; compose decides what is published
    syslog_port: int = 5140        # 0 = no UDP listener
    syslog_published: int = 0      # the port senders use, when published under another number
    workers: int = 4
    queue_max: int = 50_000
    max_datagram_bytes: int = 8192
    rcvbuf_bytes: int = 4 * 1024 * 1024   # asked of the kernel; it grants up to net.core.rmem_max
    migrations_dir: str = ""


def load_env(environ: Mapping[str, str] | None = None) -> Env:
    """Read process settings. Raises MissingSetting / RuntimeError naming the variable."""
    environ = os.environ if environ is None else environ
    require_secret("TECTUM_MODULE_SECRET", environ)
    view = config_view(environ)
    if view.error:
        raise RuntimeError(f"invalid TECTUM_SENSE__ override: {view.error}")
    env = Env(
        port=env_int("TECTUM_SENSE_PORT", 4750, environ),
        syslog_host=environ.get("TECTUM_SENSE_SYSLOG_HOST") or "0.0.0.0",
        syslog_port=env_int("TECTUM_SENSE_SYSLOG_PORT", 5140, environ),
        syslog_published=env_int("TECTUM_SENSE_SYSLOG_PUBLISHED_PORT", 0, environ),
        workers=env_int("TECTUM_SENSE_WORKERS", 4, environ),
        queue_max=env_int("TECTUM_SENSE_QUEUE_MAX", 50_000, environ),
        max_datagram_bytes=env_int("TECTUM_SENSE_MAX_DATAGRAM_BYTES", 8192, environ),
        rcvbuf_bytes=env_int("TECTUM_SENSE_RCVBUF_BYTES", 4 * 1024 * 1024, environ),
        migrations_dir=environ.get("TECTUM_MIGRATIONS_DIR") or str(MIGRATIONS_DIR),
    )
    for name, value, low, high in (
        ("TECTUM_SENSE_SYSLOG_PORT", env.syslog_port, 0, 65535),
        ("TECTUM_SENSE_SYSLOG_PUBLISHED_PORT", env.syslog_published, 0, 65535),
        ("TECTUM_SENSE_WORKERS", env.workers, 1, 64),
        ("TECTUM_SENSE_QUEUE_MAX", env.queue_max, 1, 1_000_000),
        ("TECTUM_SENSE_MAX_DATAGRAM_BYTES", env.max_datagram_bytes, 256, 65535),
        ("TECTUM_SENSE_RCVBUF_BYTES", env.rcvbuf_bytes, 65536, 256 * 1024 * 1024),
    ):
        if not low <= value <= high:
            raise RuntimeError(f"setting {name} must be between {low} and {high}")
    return env
