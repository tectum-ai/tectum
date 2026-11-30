"""Settings for the reason module.

Two config sections matter:

* ``reason:`` in tectum.yaml: this module's tunables (``ReasonConfig``), served by core,
  overridable with ``TECTUM_REASON__<KEY>``.
* ``models:`` in tectum.yaml: the shared model lineup (endpoints, what the host has and
  what Tectum may use of it, contributors, synthesis, embed). Read from core.
  ``reason.models`` may override any of it, which is also how the module runs without core.

The model host is assumed to be shared with other work, so nothing is chosen
automatically: contributors and the synthesis model must be named (``Lineup.problems``).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field
from tectum_common.config import ModuleConfig
from tectum_common.modelguard import (DEFAULT_KEEP_ALIVE, DEFAULT_MAX_MODEL_GB, client_profile,
                                      keep_alive_value, model_entry, same_model, think_value)
from tectum_common.modelpool import PoolEndpoint, arbiter_endpoints, pool_endpoints
from tectum_common.siteconfig import require_secret
from tectum_common.settings import env_int

from . import MODULE

log = logging.getLogger("tectum.reason.config")

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class ReasonConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    min_answers: int = Field(
        default=1, ge=1, description="Answers needed to go on to analysis and synthesis."
    )
    model_timeout_s: float = Field(default=240.0, gt=0, le=1800, description="Hard cap per model call.")
    probe_timeout_s: float = Field(default=5.0, gt=0, le=60, description="Cap on listing an endpoint's models.")
    temperature: float = Field(default=0.2, ge=0, le=2)
    context_chars: int = Field(
        default=6000, ge=0, description="Characters of fetched context given to every contributor."
    )
    unknown_model_gb: float = Field(
        default=8.0, ge=0, description="VRAM assumed for a local model whose size is not reported."
    )
    vram_overhead: float = Field(
        default=1.2, ge=1, le=3, description="Model file size times this = VRAM it is planned to need."
    )
    allow_over_budget: bool = Field(
        default=False, description="Run a model larger than the VRAM budget anyway, alone."
    )
    contributor_count: Literal[1, 3, 5] = Field(
        default=3,
        description="Contributors one run uses by default: 1, 3 or 5 (odd, so a vote can break "
                    "a tie). Never more than models.max_contributors.")
    contributors_one_at_a_time: bool = Field(
        default=True,
        description="Run contributors one after another, each loaded alone, even when they "
                    "would fit together, so the arbiter only ever loads one model at a time.")
    claims_model: str = Field(default="", description="Model that extracts claims. Empty = synthesis model.")
    max_claims_per_answer: int = Field(default=12, ge=1, le=40)
    claim_match_threshold: float = Field(
        default=0.80, ge=0, le=1, description="Similarity at which two claims count as the same claim."
    )
    grounding: Literal["auto", "always", "never"] = Field(
        default="auto",
        description="Fetch sources first. auto = for every question except one with a single "
                    "fixed answer (intent direct) or one about this site's own logs or network "
                    "(intents logs, network).",
    )
    fetch_mode: Literal["quick", "standard", "deep"] = "quick"
    fetch_wait_s: float = Field(default=90.0, ge=0, le=900, description="Longest wait for fetched context.")
    use_memory: bool = True
    store_to_memory: bool = Field(
        default=True,
        description="Keep a finished synthesis in memory, when the store policy allows it: grounded "
                    "by fetch, or enough models in enough agreement; never a template or a non-answer.",
    )
    store_min_contributors: int = Field(
        default=3, ge=1, le=8,
        description="Ungrounded runs: models that must have answered for the synthesis to be kept.",
    )
    store_min_agreement: float = Field(
        default=0.8, ge=0, le=1,
        description="Ungrounded runs: agreement needed for the synthesis to be kept.",
    )
    fetch_url: str = "http://fetch:4730"
    memory_url: str = "http://memory:4740"
    lease_s: float = Field(default=600.0, ge=30, description="A run not renewed for this long is reclaimed.")
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    poll_s: float = Field(default=5.0, ge=0.5, description="How often an idle worker looks for work.")
    runs_retention_days: float = Field(
        default=90.0, ge=0,
        description="Finished runs and what was recorded for them (answers, similarities, "
                    "claims) are deleted after this many days. 0 = keep forever. The per-model "
                    "drift history is kept.",
    )
    busy_retry_s: float = Field(
        default=60.0, ge=1, le=3600,
        description="When the model host has no room beside what else is resident, the run goes "
                    "back on the queue for this long. No attempt is spent.",
    )
    lease_priority: Literal["interactive", "normal", "background"] = Field(
        default="normal",
        description="The priority a run asks the arbiter for (when an arbiter is registered).")
    lease_wait_s: float = Field(
        default=60.0, ge=0, le=900,
        description="How long a worker keeps a run's place in the arbiter's queue before it puts "
                    "the run back on Tectum's own queue (busy_retry_s) and takes other work.")
    busy_max_wait_h: float = Field(
        default=24.0, ge=0,
        description="A run that has waited this long for room on the model host fails, with a "
                    "note saying so. 0 = wait for ever.",
    )
    model_drift_retention_days: float = Field(
        default=730.0, ge=0,
        description="Per-model drift rows are deleted after this many days. 0 = keep forever. "
                    "They outlive the runs they were measured on (runs_retention_days).",
    )
    models: dict[str, Any] = Field(
        default_factory=dict,
        description="Overrides for the shared models section (endpoints, vram_budget_gb, "
                    "contributors, synthesis, embed).",
    )


DEFAULTS: dict[str, Any] = ReasonConfig().model_dump()


class ConfigView:
    """Typed view of tectum_common's ModuleConfig; keeps the last good version."""

    def __init__(self, source: ModuleConfig) -> None:
        self.source = source
        self.error: str | None = None
        self._seen: Any = None
        self._current = ReasonConfig()
        self()

    def __call__(self) -> ReasonConfig:
        raw = self.source.value
        if raw is not self._seen:
            self._seen = raw
            try:
                self._current = ReasonConfig.model_validate(raw)
                self.error = None
            except ValueError as exc:
                self.error = str(exc).replace("\n", " ")[:300]
                log.error("invalid reason config; keeping the previous one",
                          extra={"reason": self.error})
        return self._current


def config_view(environ: Mapping[str, str] | None = None) -> ConfigView:
    return ConfigView(ModuleConfig(MODULE, DEFAULTS, environ))


_named = model_entry   # ``name`` or ``{model: name, allow_large: true}``


ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def _gb(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


@dataclass(frozen=True)
class Lineup:
    """The shared ``models`` section, merged with ``reason.models`` overrides."""

    endpoints: tuple[dict[str, Any], ...] = ()
    vram_budget_gb: float = 24.0      # Tectum's share: the most one batch may plan to use
    gpu_total_gb: float = 24.0        # what the host has; other work's resident models count against it
    max_model_gb: float = DEFAULT_MAX_MODEL_GB   # reason's cap: its client profile's, else the default
    client_allow_large: bool = False             # models.clients.reason.allow_large
    exclusive_allowed: bool = True               # may a run with a large model take the whole host
    max_contributors: int = 5                    # models.max_contributors: models in one run, at most
    gpu_card_gb: float = 24.0                    # models.gpu_card_gb: the largest single card
    keep_alive: str | int = DEFAULT_KEEP_ALIVE
    contributors: tuple[str, ...] = ()
    synthesis: str = ""
    allow_large: frozenset[str] = field(default_factory=frozenset)   # entries with allow_large: true
    embed_endpoint: dict[str, Any] | None = None
    embed_model: str = ""
    # Ollama's ``think``: models.think is the site default (false: small models spend their
    # whole budget reasoning and return no text); an entry's own ``think`` overrides it.
    think: bool | str = False
    think_models: tuple[tuple[str, bool | str], ...] = ()

    def think_for(self, model: str) -> bool | str:
        """The ``think`` value sent with every chat call to `model`: its entry's, else the
        site default. The same value whatever the call is for (answer, claims, synthesis)."""
        for name, value in self.think_models:
            if same_model(model, name):
                return value
        return self.think

    def problems(self) -> list[str]:
        """Why no run can be planned, from the configuration alone. Empty contributors or
        synthesis are not a problem: defaults are chosen from what the host has."""
        return [] if self.endpoints else ["models.endpoints is empty: no model endpoint configured"]

    def may_be_large(self, model: str) -> bool:
        return self.client_allow_large or any(same_model(model, name) for name in self.allow_large)

    def gpu_total_for(self, endpoint_name: str) -> float:
        """An endpoint entry may state its own host's size (``gpu_total_gb``)."""
        for e in self.endpoints:
            if e["name"] == endpoint_name and e.get("gpu_total_gb") is not None:
                return float(e["gpu_total_gb"])
        return self.gpu_total_gb

    def gpu_card_for(self, endpoint_name: str | None) -> float:
        """The largest card of the host an endpoint runs on: its own ``gpu_card_gb``, else
        its own ``gpu_total_gb``, else ``models.gpu_card_gb``. A model is fitted against
        the cards of the endpoint it is on."""
        for e in self.endpoints:
            if e["name"] == endpoint_name:
                for key in ("gpu_card_gb", "gpu_total_gb"):
                    if e.get(key) is not None:
                        return float(e[key])
        return self.gpu_card_gb

    @property
    def arbiter_endpoints(self) -> frozenset[str] | None:
        """Endpoints the arbiter grants leases for; None = every Ollama endpoint (no entry
        says, as before the pool)."""
        return arbiter_endpoints(self.endpoints)

    def pool(self) -> list[PoolEndpoint]:
        return pool_endpoints(self.endpoints)

    @classmethod
    def from_sections(cls, shared: Mapping[str, Any] | None, override: Mapping[str, Any]) -> "Lineup":
        merged: dict[str, Any] = {**(shared or {}), **override}
        # The pool, best first (priority, then the order of the list): the first endpoint
        # that has a model is where it runs (tectum_common.modelpool).
        endpoints = [e.as_dict() for e in pool_endpoints(merged.get("endpoints"))]
        embed = merged.get("embed") if isinstance(merged.get("embed"), dict) else {}
        embed_endpoint = embed.get("endpoint")
        if isinstance(embed_endpoint, str):  # a name: resolve it against the endpoints we have
            embed_endpoint = next((e for e in endpoints if e["name"] == embed_endpoint), None)
        elif isinstance(embed_endpoint, dict) and embed_endpoint.get("url"):
            embed_endpoint = {"name": str(embed_endpoint.get("name", "")),
                              "kind": embed_endpoint.get("kind", "ollama"),
                              "url": str(embed_endpoint["url"]).rstrip("/")}
        else:
            embed_endpoint = None
        budget = _gb(merged.get("vram_budget_gb", 24.0), 24.0)
        profile = client_profile(merged, MODULE)
        try:
            max_contributors = max(1, min(8, int(merged.get("max_contributors", 5))))
        except (TypeError, ValueError):
            max_contributors = 5
        raw_entries = list(merged.get("contributors") or [])
        named = [_named(m) for m in raw_entries]
        synthesis, synthesis_large = _named(merged.get("synthesis"))
        embed_model = str(embed.get("model") or "").strip()
        large = {name for name, allowed in named if name and allowed}
        if synthesis and synthesis_large:
            large.add(synthesis)
        if embed_model and embed.get("allow_large") is True:
            large.add(embed_model)
        think_models: dict[str, bool | str] = {}
        for entry in [*raw_entries, merged.get("synthesis")]:   # the synthesis entry wins
            name, _ = _named(entry)
            value = think_value(entry.get("think")) if isinstance(entry, Mapping) else None
            if name and value is not None:
                think_models[name] = value
        site_think = think_value(merged.get("think"))
        return cls(
            endpoints=tuple(endpoints),
            vram_budget_gb=budget,
            # Not stated: assume the host has no more than Tectum's own share, which is the
            # careful reading on a shared host.
            gpu_total_gb=_gb(merged.get("gpu_total_gb"), budget) if merged.get("gpu_total_gb") is not None else budget,
            max_model_gb=profile.max_model_gb,
            client_allow_large=profile.allow_large,
            # A run with a large model needs the host to itself. Without a profile that is
            # allowed (the size cap already decided which models may be large); a profile
            # decides for itself.
            exclusive_allowed=profile.exclusive_allowed if profile.listed else True,
            max_contributors=max_contributors,
            # The largest single card. Not stated: the whole host is taken as one card.
            gpu_card_gb=_gb(merged.get("gpu_card_gb"), budget) if merged.get("gpu_card_gb") is not None
            else (_gb(merged.get("gpu_total_gb"), budget) if merged.get("gpu_total_gb") is not None else budget),
            keep_alive=keep_alive_value(merged.get("keep_alive", DEFAULT_KEEP_ALIVE)),
            contributors=tuple(dict.fromkeys(name for name, _ in named if name)),
            synthesis=synthesis,
            allow_large=frozenset(large),
            embed_endpoint=embed_endpoint,
            embed_model=embed_model,
            think=False if site_think is None else site_think,
            think_models=tuple(think_models.items()),
        )


@dataclass(frozen=True)
class Env:
    port: int = 4720
    model_api_key: str = ""
    migrations_dir: str = ""


def load_env(environ: Mapping[str, str] | None = None) -> Env:
    """Read process settings. Raises MissingSetting naming the absent variable."""
    environ = os.environ if environ is None else environ
    require_secret("TECTUM_MODULE_SECRET", environ)
    view = config_view(environ)
    if view.error:
        raise RuntimeError(f"invalid TECTUM_REASON__ override: {view.error}")
    return Env(
        port=env_int("TECTUM_REASON_PORT", 4720, environ),
        model_api_key=environ.get("TECTUM_REASON_MODEL_API_KEY") or "",
        migrations_dir=environ.get("TECTUM_MIGRATIONS_DIR") or str(MIGRATIONS_DIR),
    )
