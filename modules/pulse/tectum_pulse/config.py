"""Settings for the pulse module: the ``pulse:`` section of tectum.yaml."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field
from tectum_common.config import ModuleConfig
from tectum_common.siteconfig import require_secret
from tectum_common.settings import env_int

from . import MODULE

log = logging.getLogger("tectum.pulse.config")


class HostAgent(BaseModel):
    """A host agent to show on the Hosts page (deploy/host/: read-only, plain HTTP)."""

    model_config = ConfigDict(extra="ignore")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$", description="Shown, and used in links.")
    url: str = Field(pattern=r"^https?://", description="Base URL of its agent, e.g. http://host.docker.internal:4780.")
    arbiter: bool = Field(default=False,
                          description="The GPU arbiter registered with core watches this host: show "
                                      "its image-service failures and split models here too.")


class PulseConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_hours: float = Field(default=12.0, gt=0, le=720, description="How long a login lasts.")
    cookie_secure: Literal["auto", "always", "never"] = Field(
        default="auto",
        description="Secure flag on the session cookie: auto = when the request arrived over https.",
    )
    login_attempts_per_minute: int = Field(default=10, ge=1, le=600,
                                           description="Per client address.")
    gateway_url: str = Field(
        default="http://gateway:4710",
        description="Where keys are checked at login, when the registry does not list the gateway.",
    )
    backend_timeout_s: float = Field(default=5.0, gt=0, le=60,
                                     description="Cap on every call to core or a module.")
    page_size: int = Field(default=50, ge=5, le=500)
    refresh_s: int = Field(default=0, ge=0, le=3600,
                           description="Auto-refresh the Status page every this many seconds. 0 = off.")
    hosts: list[HostAgent] = Field(default_factory=list, max_length=16,
                                   description="Host agents for the Hosts page. Empty = the page explains how to add one.")


DEFAULTS: dict[str, Any] = PulseConfig().model_dump()


class ConfigView:
    def __init__(self, source: ModuleConfig) -> None:
        self.source = source
        self.error: str | None = None
        self._seen: Any = None
        self._current = PulseConfig()
        self()

    def __call__(self) -> PulseConfig:
        raw = self.source.value
        if raw is not self._seen:
            self._seen = raw
            try:
                self._current = PulseConfig.model_validate(raw)
                self.error = None
            except ValueError as exc:
                self.error = str(exc).replace("\n", " ")[:300]
                log.error("invalid pulse config; keeping the previous one",
                          extra={"reason": self.error})
        return self._current


@dataclass(frozen=True)
class Env:
    port: int = 4760


def load_env(environ: Mapping[str, str] | None = None) -> Env:
    environ = os.environ if environ is None else environ
    require_secret("TECTUM_MODULE_SECRET", environ)
    view = ConfigView(ModuleConfig(MODULE, DEFAULTS, environ))
    if view.error:
        raise RuntimeError(f"invalid TECTUM_PULSE__ override: {view.error}")
    return Env(port=env_int("TECTUM_PULSE_PORT", 4760, environ))
