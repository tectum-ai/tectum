"""Settings for the arbiter: the ``arbiter:`` section of tectum.yaml (served by core,
overridable with ``TECTUM_ARBITER__<KEY>``), plus the shared ``models:`` section for
the host's size and the client profiles."""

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

log = logging.getLogger("tectum.arbiter.config")


class ComfyConfig(BaseModel):
    """An image-generation service with a ComfyUI-style API on the same host. Off unless
    `url` is set. It is other people's work: a running job is never interrupted."""

    model_config = ConfigDict(extra="ignore")
    url: str = Field(default="", description="Base URL of the service (GET /queue). Empty = not watched.")
    purpose: str = Field(default="image generation (ComfyUI)",
                         description="How its work is described to someone who is waiting.")
    typical_job_s: float = Field(default=120.0, ge=1, description="Used to estimate how long a running job takes.")
    stop_command: str = Field(
        default="",
        description="Command that stops the service, e.g. a service manager's stop. When a lease "
                    "needs the VRAM the service holds, the arbiter waits for a running job to "
                    "finish, then runs this. Empty (with start_command) = never stopped: the "
                    "lease waits.")
    start_command: str = Field(
        default="", description="Command that starts it again, run once the last lease that "
                                "needed its room is released.")
    command_timeout_s: float = Field(default=30.0, gt=0, le=600)
    control_socket: str = Field(
        default="",
        description="Unix socket of the host control service (deploy/host/model-host), mounted into "
                    "the container. When set, the service is stopped and started through it "
                    "(the commands above are not used) and its journal is read from it when a "
                    "start fails.")
    free_before_stop: bool = Field(
        default=True,
        description="When a lease needs VRAM the idle service holds, first ask it to let go "
                    "(POST /free: unload models, free memory), look at the cards again, and stop "
                    "it only if that was not enough. Its queue must be empty.")
    free_cooldown_s: float = Field(default=60.0, ge=0, le=3600,
                                   description="Ask it to free memory at most this often.")
    start_timeout_s: float = Field(
        default=120.0, ge=5, le=1800,
        description="After a start, how long it has to answer GET /system_stats before it is "
                    "marked failed (with its last journal lines) and started again later.")
    journal_lines: int = Field(default=50, ge=1, le=500,
                               description="Journal lines kept with a failed start.")
    free_for_split: bool = Field(
        default=True,
        description="When the model server loads a model partly into system RAM and the idle "
                    "service (nothing running, nothing waiting) holds VRAM on the same card, ask it "
                    "to let go (POST /free) before the split model is unloaded, so the model loads "
                    "whole on its next request instead of splitting again. A busy service is left "
                    "alone and the model is only unloaded.")
    free_wait_s: float = Field(default=15.0, ge=0, le=120,
                               description="After that /free, how long to wait for its VRAM to drop "
                                           "before the model is unloaded anyway.")
    idle_release_gb: float | None = Field(
        default=None, ge=0,
        description="Release the idle service's VRAM (POST /free) when it has held more than this "
                    "many GB with an empty queue for idle_release_min minutes. Empty = never.")
    idle_release_min: float = Field(default=10.0, ge=1, le=1440,
                                    description="Minutes idle before idle_release_gb applies.")
    idle_gpu_s: float = Field(
        default=60.0, ge=0, le=3600,
        description="The service is freed (POST /free) or stopped only when its queue is empty "
                    "AND the GPU it is on has read 0% utilization at every look for this many "
                    "seconds. Never mid-generation, never while the GPU is above 0%. A card that "
                    "does not report utilization never counts as idle. 0 = 0% at this look.")
    process_match: str = Field(
        default="comfyui",
        description="A GPU process whose name contains this (case-insensitive) is the service. "
                    "Its VRAM as the card reports it counts as held by the service, whatever the "
                    "service itself reports (node caches outside torch's own pool are invisible "
                    "to it). Empty = take the service's own figure only.")

    @property
    def may_pause(self) -> bool:
        # Both or neither: a service is never stopped without a way to bring it back.
        return bool(self.control_socket.strip()
                    or (self.stop_command.strip() and self.start_command.strip()))


class ArbiterConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    endpoint: dict[str, Any] | str | None = Field(
        default=None, description="The model server to watch: a name from models.endpoints.")
    nvidia_smi: str = Field(default="nvidia-smi",
                            description="Program that reports the cards. Empty = do not look.")
    host_agent_url: str = Field(
        default="",
        description="A host agent on the model host (deploy/host/), e.g. http://host.docker.internal:4780. "
                    "In a container nvidia-smi cannot see the host's processes; the agent lists each "
                    "GPU process with its VRAM and systemd unit, so the arbiter can tell what the image "
                    "service really holds. Empty = nvidia-smi's own process list only.")
    comfyui: ComfyConfig = ComfyConfig()
    gpu_total_gb: float | None = Field(
        default=None, ge=0,
        description="The host's VRAM when the cards cannot be read. Default: models.gpu_total_gb.")
    lease_ttl_s: float = Field(default=45.0, ge=5, le=600,
                               description="A lease, or a place in the queue, that is not renewed "
                                           "for this long is gone.")
    default_max_s: float = Field(default=600.0, ge=1, description="Longest a lease lasts when it does not say.")
    max_max_s: float = Field(default=3600.0, ge=1, description="Longest a lease may ask for.")
    poll_s: float = Field(default=5.0, ge=1, le=60, description="How often the host is looked at.")
    probe_timeout_s: float = Field(default=5.0, gt=0, le=60)
    exclusive_tolerance_gb: float = Field(
        default=4.0, ge=0,
        description="VRAM used by things the arbiter cannot name (a desktop, a monitor tool) that "
                    "does not stand in the way of a lease on the whole host.")
    models: dict[str, Any] = Field(
        default_factory=dict,
        description="Overrides for the shared models section (gpu_total_gb, clients).")
    split_guard: Literal["unload", "report", "off"] = Field(
        default="unload",
        description="A model the server loaded partly into system RAM (it did not fit on the "
                    "cards) runs many times slower and can push the host into swap. unload: "
                    "unload it, whoever loaded it, and say so; report: only say so; off: ignore.")
    split_grace_s: float = Field(default=10.0, ge=0, le=600,
                                 description="How long a model must stay split before the guard acts.")
    split_tolerance: float = Field(default=0.02, ge=0, le=0.5,
                                   description="Share of a model allowed off the cards before it counts as split.")
    spread_guard: Literal["unload", "report", "off"] = Field(
        default="unload",
        description="A model wholly in VRAM but spread across cards while it would fit on one "
                    "runs slower and takes room on the second card. unload: free an idle image "
                    "service on the card it would fit on if needed, then unload it so it loads "
                    "again (never while a lease is granted); report: only say so; off: ignore.")
    spread_min_gb: float = Field(default=1.0, ge=0.1, le=16,
                                 description="Less of a model than this on a card does not count as part "
                                             "of it there (a model server keeps a small context on every card).")
    spread_margin_gb: float = Field(default=1.0, ge=0, le=16,
                                    description="Room left over on the one card for a spread model to count "
                                                "as fitting there.")
    spread_retry_s: float = Field(default=3600.0, ge=60, le=86400,
                                  description="After an unload for spreading, a model that comes back spread "
                                              "within this long is only reported: the model server spread it "
                                              "again by itself, and unloading again would not help.")

    def ollama_url(self) -> str:
        ep = self.endpoint
        if isinstance(ep, dict) and ep.get("kind", "ollama") == "ollama" and ep.get("url"):
            return str(ep["url"]).rstrip("/")
        return ""


DEFAULTS: dict[str, Any] = ArbiterConfig().model_dump()


class ConfigView:
    """Typed view of tectum_common's ModuleConfig; keeps the last good version."""

    def __init__(self, source: ModuleConfig) -> None:
        self.source = source
        self.error: str | None = None
        self._seen: Any = None
        self._current = ArbiterConfig()
        self()

    def __call__(self) -> ArbiterConfig:
        raw = self.source.value
        if raw is not self._seen:
            self._seen = raw
            try:
                self._current = ArbiterConfig.model_validate(raw)
                self.error = None
            except ValueError as exc:
                self.error = str(exc).replace("\n", " ")[:300]
                log.error("invalid arbiter config; keeping the previous one", extra={"reason": self.error})
        return self._current


def config_view(environ: Mapping[str, str] | None = None) -> ConfigView:
    return ConfigView(ModuleConfig(MODULE, DEFAULTS, environ))


@dataclass(frozen=True)
class Env:
    port: int = 4770
    state_file: str = ""   # remembers that the image service was stopped, across a restart


def load_env(environ: Mapping[str, str] | None = None) -> Env:
    """Read process settings. Raises MissingSetting naming the absent variable."""
    environ = os.environ if environ is None else environ
    require_secret("TECTUM_MODULE_SECRET", environ)
    view = config_view(environ)
    if view.error:
        raise RuntimeError(f"invalid TECTUM_ARBITER__ override: {view.error}")
    return Env(port=env_int("TECTUM_ARBITER_PORT", 4770, environ),
               state_file=environ.get("TECTUM_ARBITER_STATE_FILE") or "")
