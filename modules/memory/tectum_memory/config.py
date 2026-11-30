"""Settings for the memory module.

``Env`` is read once from the environment (a missing required variable stops
the process at boot, named). ``MemoryConfig`` is the ``memory:`` section of
``tectum.yaml``, resolved by tectum_common as defaults -> core ->
``TECTUM_MEMORY__*`` overrides and re-read while running.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Literal

from pydantic import BaseModel, ConfigDict, Field
from tectum_common.config import ModuleConfig
from tectum_common.modelguard import endpoint_policy
from tectum_common.siteconfig import require_secret
from tectum_common.settings import env_int

from . import MODULE

log = logging.getLogger("tectum.memory.config")


class EmbedConfig(BaseModel):
    """The embedding model. Optional: with none reachable, entries are stored
    without a vector, an embed job waits on the queue, and recall uses full text.

    ``endpoint`` names an entry of ``models.endpoints`` in tectum.yaml; core serves it
    resolved to ``{name, kind, url}``.
    """

    model_config = ConfigDict(extra="ignore")
    endpoint: dict[str, Any] | str | None = Field(
        default=None, description="Name of a model endpoint from models.endpoints."
    )
    model: str = Field(default="", description="Embedding model name. Must be named: none is "
                                               "picked from what the endpoint has.")
    pin_endpoint: bool = Field(
        default=False,
        description="Always use `endpoint`, never the pool's choice. Off: the model goes to the "
                    "highest-priority healthy server in models.endpoints that has it, and "
                    "`endpoint` is used only when the pool cannot be read or no server has it. "
                    "On: e.g. endpoint gpu2 keeps embeddings on that server; while it is down "
                    "there are no vectors (full-text recall, a queued embed job), and no other "
                    "server is loaded instead.",
    )
    allow_large: bool = Field(
        default=False,
        description="Use this model even if it is larger than models.max_model_gb.",
    )
    timeout_s: float = Field(default=10.0, gt=0, le=120)
    cooldown_s: float = Field(
        default=30.0, ge=0, description="After a failure, do not call the endpoint for this long."
    )
    prefixes: dict[str, dict[str, str]] = Field(
        default_factory=lambda: {
            "nomic-embed-text": {"query": "search_query: ", "document": "search_document: "},
        },
        description=(
            "Task prefixes by embedding model. Some models are trained to be told what a "
            "text is for: `document` is put before what is stored, `query` before what is "
            "looked up. Keyed by model name (the part before any `:tag`); a model not "
            "listed gets none. Changing a model's document prefix re-embeds its entries."
        ),
    )

    stored_as: Literal["query", "document"] = Field(
        default="query",
        description=(
            "Which prefix the stored text gets. Memory indexes an entry by its *question*, and "
            "a lookup is a question too, so both sides get the query prefix by default: the "
            "same question then scores close to 1 against itself. `document` gives the stored "
            "side the document prefix instead."
        ),
    )

    def stored_prefix(self) -> str:
        """The prefix put before what is stored (the indexed question)."""
        return self.prefix_for(self.stored_as)

    def prefix_for(self, role: str) -> str:
        """The prefix for `role` ("query" or "document") under the configured model, or ""."""
        model = self.model.strip()
        base = model.split(":", 1)[0]
        best = ""
        for key in self.prefixes:
            if (key == model or key == base or base.startswith(key)) and len(key) > len(best):
                best = key
        return str(self.prefixes[best].get(role) or "") if best else ""

    def label(self) -> str:
        """What a stored vector is tagged with. Vectors are only comparable when the model
        and the prefix the stored text was given are the same, so both are in the tag."""
        prefix = self.stored_prefix().strip()
        return f"{self.model.strip()}|{prefix}" if prefix else self.model.strip()

    def policy(self) -> tuple[float, str | int]:
        """(max_model_gb, keep_alive) for the endpoint: core sends both with the resolved
        endpoint, from the models section (tectum_common.modelguard)."""
        return endpoint_policy(self.endpoint)

    def target(self) -> tuple[str, str, str] | None:
        """(kind, base url, model) when an endpoint is resolved and a model is named."""
        ep = self.endpoint
        if not isinstance(ep, dict) or not self.model.strip():
            return None  # absent, or a name core could not resolve
        url, kind = str(ep.get("url") or "").strip(), ep.get("kind", "ollama")
        if not url or kind not in ("ollama", "openai"):
            return None
        return kind, url.rstrip("/"), self.model.strip()


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hit_threshold: float = Field(
        default=0.90, ge=0, le=1,
        description="Minimum cosine similarity for a recall hit. Measured with nomic-embed-text and "
                    "the query prefix on both sides: a repeated question scores 1.0, 0.90 still "
                    "catches most paraphrases, and below it a different question about the same "
                    "subject starts to hit (a wrong answer served from memory).",
    )
    ttl_days: dict[str, float] = Field(
        default_factory=lambda: {"direct": 365, "reference": 30, "news": 1, "logs": 0, "network": 0},
        description="How long an entry stays fresh, by intent. 0 = never stored.",
    )
    default_ttl_days: float = Field(default=7, ge=0, description="TTL for an intent not listed.")
    recall_limit_max: int = Field(default=10, ge=1, le=50)
    fulltext_min_coverage: float = Field(
        default=0.6, ge=0, le=1,
        description="Full-text fallback: share of the query's terms an entry must contain.",
    )
    max_content_chars: int = Field(default=100_000, ge=100)
    embed: EmbedConfig = EmbedConfig()
    embed_job_max_attempts: int = Field(default=5, ge=1, le=20)
    embed_poll_s: float = Field(default=15.0, ge=1, description="How often queued embed jobs are tried.")
    cleanup_interval_s: float = Field(default=600.0, ge=10, description="How often expired entries are deleted.")

    def ttl_for(self, intent: str) -> float:
        return float(self.ttl_days.get(intent, self.default_ttl_days))


DEFAULTS: dict[str, Any] = MemoryConfig().model_dump()


class ConfigView:
    """Typed view of tectum_common's ModuleConfig; keeps the last good version."""

    def __init__(self, source: ModuleConfig) -> None:
        self.source = source
        self.error: str | None = None
        self._seen: Any = None
        self._current = MemoryConfig()
        self()

    def __call__(self) -> MemoryConfig:
        raw = self.source.value
        if raw is not self._seen:
            self._seen = raw
            try:
                self._current = MemoryConfig.model_validate(raw)
                self.error = None
            except ValueError as exc:
                self.error = str(exc).replace("\n", " ")[:300]
                log.error("invalid memory config; keeping the previous one",
                          extra={"reason": self.error})
        return self._current


def config_view(environ: Mapping[str, str] | None = None) -> ConfigView:
    return ConfigView(ModuleConfig(MODULE, DEFAULTS, environ))


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


@dataclass(frozen=True)
class Env:
    port: int = 4740
    embed_api_key: str = ""
    migrations_dir: str = ""


def load_env(environ: Mapping[str, str] | None = None) -> Env:
    """Read process settings. Raises MissingSetting naming the absent variable."""
    environ = os.environ if environ is None else environ
    require_secret("TECTUM_MODULE_SECRET", environ)
    view = config_view(environ)
    if view.error:
        raise RuntimeError(f"invalid TECTUM_MEMORY__ override: {view.error}")
    return Env(
        port=env_int("TECTUM_MEMORY_PORT", 4740, environ),
        embed_api_key=environ.get("TECTUM_MEMORY_EMBED_API_KEY") or "",
        migrations_dir=environ.get("TECTUM_MIGRATIONS_DIR") or str(MIGRATIONS_DIR),
    )
