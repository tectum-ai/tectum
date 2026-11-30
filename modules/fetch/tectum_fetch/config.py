"""Settings for the fetch module.

Two layers:

* ``Env``: process settings and secrets, read once from the environment. A
  missing required variable stops the process at boot with the variable named.
* ``FetchConfig``: the ``fetch:`` section of ``tectum.yaml``. tectum_common
  resolves it as defaults -> core -> ``TECTUM_FETCH__*`` overrides and re-reads
  it while running; ``ConfigView`` validates each new version and keeps the
  last good one if core ever serves something invalid.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from tectum_common.config import ModuleConfig
from tectum_common.modelguard import endpoint_policy
from tectum_common.siteconfig import require_secret
from tectum_common.settings import MissingSetting, env_int

from . import MODULE
from .labels import check_setting as check_bias_labels
from .labels import normalise_domain, valid_domain

log = logging.getLogger("tectum.fetch.config")

# Baked into the image at /app/migrations; next to the package in a source checkout.
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

# The search service bundled under compose profile `search`.
BUNDLED_SEARCH_URL = "http://searxng:8080/search"


class SourceToggles(BaseModel):
    model_config = ConfigDict(extra="ignore")
    rss: bool = True
    web: bool = True
    wiki: bool = True


SOURCE_TYPES = ("rss", "web", "wiki")
_EMAIL = re.compile(r"^[^@\s()<>;,]{1,64}@[^@\s()<>;,]+\.[^@\s()<>;,.]{2,}$")
_URL = re.compile(r"^https?://[^\s()<>;,]+$")
_NAME_FORBIDDEN = set("();<>")


def _printable(value: str) -> bool:
    return all(ord(c) >= 32 and ord(c) != 127 for c in value)


class Contact(BaseModel):
    """Who to contact about Tectum's requests, added to the User-Agent.

    All empty (the default) means no contact. Otherwise a name and at least one of
    email or url. SEC EDGAR, for one, refuses requests without a name and an email.
    """

    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="", max_length=80, description="Person or organisation.")
    email: str = Field(default="", max_length=254, description="Contact email address.")
    url: str = Field(default="", max_length=200, description="Contact page (http or https).")

    @field_validator("name", "email", "url", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else ("" if value is None else value)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if value and (not _printable(value) or _NAME_FORBIDDEN & set(value)):
            raise ValueError("name must be printable and contain none of ( ) ; < >")
        return value

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        if value and not _EMAIL.match(value):
            raise ValueError(f"{value!r} is not an email address")
        return value

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        if value and not _URL.match(value):
            raise ValueError("url must start with http:// or https:// and contain no spaces, "
                             "( ) ; or ,")
        return value

    @model_validator(mode="after")
    def _complete(self) -> "Contact":
        if (self.email or self.url) and not self.name:
            raise ValueError("a contact needs a name as well as an email or url")
        if self.name and not (self.email or self.url):
            raise ValueError("a contact needs an email or url as well as a name")
        return self

    def is_set(self) -> bool:
        return bool(self.name)

    def comment(self) -> str:
        """The User-Agent comment, e.g. (Jane Doe; jane@example.org)."""
        return "(" + "; ".join(p for p in (self.name, self.email, self.url) if p) + ")"


class IntentModelConfig(BaseModel):
    """Optional model used to classify and expand queries.

    ``endpoint`` names an entry of ``models.endpoints`` in tectum.yaml; core serves it
    resolved to ``{name, kind, url}``. No endpoint, or no model, means the rule-based
    classifier is used.
    """

    model_config = ConfigDict(extra="ignore")
    endpoint: dict[str, Any] | str | None = Field(
        default=None, description="Name of a model endpoint from models.endpoints."
    )
    model: str = Field(default="", description="Model name. Must be named: none is picked from "
                                               "what the endpoint has.")
    allow_large: bool = Field(
        default=False,
        description="Use this model even if it is larger than models.max_model_gb.",
    )
    timeout_s: float = Field(default=6.0, gt=0, le=60)
    cooldown_s: float = Field(
        default=60.0, ge=0, description="After a failure, skip the model for this long."
    )

    def policy(self) -> tuple[float, str | int]:
        """(max_model_gb, keep_alive) for the endpoint: core sends both with the resolved
        endpoint, from the models section (tectum_common.modelguard)."""
        return endpoint_policy(self.endpoint)

    def target(self) -> tuple[str, str] | None:
        """(kind, base url) when an endpoint is resolved and a model is named."""
        ep = self.endpoint
        if not isinstance(ep, dict) or not self.model.strip():
            return None  # absent, or a name core could not resolve
        url, kind = str(ep.get("url") or "").strip(), ep.get("kind", "ollama")
        if not url or kind not in ("ollama", "openai"):
            return None
        return kind, url.rstrip("/")


class FetchConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    workers: int = Field(default=2, ge=0, description="Suggested fetch-worker replica count.")
    worker_concurrency: int = Field(default=2, ge=1, le=16, description="Jobs per worker process.")
    per_host_rps: float = Field(
        default=1.0, gt=0, le=50, description="Requests per second allowed to any one host."
    )
    rate_wait_max_s: float = Field(
        default=30.0, ge=0, description="Longest a worker waits for a host slot before requeueing."
    )
    sources: SourceToggles = SourceToggles()

    rss_feeds: list[str] = Field(default_factory=list, description="Feed URLs used for news.")
    rss_max_feeds: int = Field(default=6, ge=0, le=50)
    rss_entries_per_feed: int = Field(default=5, ge=1, le=50)
    bias_labels: str = Field(
        default="default",
        description="Bias labels shown next to sources: 'default' (the table that ships "
                    "with Tectum), 'none' (no labels anywhere) or a path to a local JSON "
                    "file layered over the default table (relative paths are read from the "
                    "config directory). A bad file is reported and the default table used.",
    )
    lean_map: dict[str, str] = Field(
        default_factory=dict,
        description="Domain -> label, applied over the bias_labels table. Ignored when "
                    "bias_labels is 'none'.",
    )
    skip_domains: list[str] = Field(
        default_factory=list, description="Domains the crawler never visits."
    )

    search_url: str = Field(
        default="",
        description=(
            "Search used to seed the crawler when a request has no seed_urls: a JSON API "
            "returning {results: [{url}]} or an HTML results page. Empty = use the bundled "
            "search service (compose profile `search`) when it is running."
        ),
    )
    bundled_search_url: str = Field(
        default=BUNDLED_SEARCH_URL,
        description="Where the bundled search service listens. Empty = never use it.",
    )
    search_query_param: str = "q"
    search_redirect_param: str = Field(
        default="uddg", description="Query parameter holding the real target in result links."
    )
    wiki_api_url: str = Field(
        default="https://en.wikipedia.org/w/api.php",
        description="MediaWiki action API. Empty disables the wiki source.",
    )
    wiki_max_articles: int = Field(default=3, ge=1, le=10)
    user_agent: str = Field(
        default="TectumFetch/0.1", min_length=1, max_length=200,
        description="Base User-Agent, sent without a contact unless one is set below.",
    )
    contact: Contact = Field(
        default_factory=Contact,
        description="Optional contact added to the User-Agent of every request. Empty = none.",
    )
    contact_overrides: dict[str, Contact] = Field(
        default_factory=dict,
        description="Per source: key is a source type (rss, web, wiki) or a domain "
                    "(subdomains match), value a contact that replaces the global one. "
                    "An empty contact sends none to that source.",
    )

    http_timeout_s: float = Field(default=15.0, gt=0, le=120, description="Hard cap per request.")
    http_retries: int = Field(default=2, ge=0, le=5)
    http_backoff_base_s: float = Field(default=0.5, ge=0, le=30)
    http_backoff_cap_s: float = Field(default=10.0, ge=0, le=120)
    max_redirects: int = Field(default=5, ge=0, le=10)
    max_bytes: int = Field(default=2_000_000, ge=1024, description="Response body cap.")
    max_content_chars: int = Field(default=8000, ge=200, description="Stored text cap per source.")
    allow_private_hosts: bool = Field(
        default=False, description="Allow fetching loopback, private and link-local addresses."
    )
    private_host_allowlist: list[str] = Field(
        default_factory=list,
        description="Hostnames exempt from the private-address block, e.g. a local search service.",
    )

    job_max_attempts: int = Field(default=3, ge=1, le=10)
    job_backoff_base_s: float = Field(default=5.0, ge=0)
    job_backoff_cap_s: float = Field(default=300.0, ge=0)
    lease_s: float = Field(
        default=120.0, ge=10, description="A running job not renewed for this long is reclaimed."
    )
    job_time_cap_s: float = Field(default=900.0, ge=5, description="Hard cap on one source job.")

    retention_days: float = Field(
        default=30.0, ge=0,
        description="Requests, their documents and contexts are deleted after this. 0 = keep.",
    )
    host_gate_idle_s: float = Field(
        default=3600.0, ge=60, description="Rate-limit rows for hosts idle this long are deleted."
    )

    obey_robots: bool = Field(
        default=True, description="Crawled pages: skip what the site's robots.txt disallows."
    )
    robots_cache_s: float = Field(
        default=3600.0, ge=0, description="How long a host's robots.txt is remembered."
    )
    crawl_delay_max_s: float = Field(
        default=10.0, ge=0, le=300,
        description="Honour a site's robots.txt Crawl-delay up to this many seconds between "
                    "requests to it (never faster than per_host_rps). 0 ignores Crawl-delay.",
    )

    on_injection: Literal["redact", "flag"] = Field(
        default="redact",
        description="redact removes instruction-like text; flag keeps it and records the finding.",
    )
    intent_model: IntentModelConfig = IntentModelConfig()

    @field_validator("bias_labels")
    @classmethod
    def _bias_labels(cls, value: str) -> str:
        return check_bias_labels(value)

    @field_validator("user_agent")
    @classmethod
    def _user_agent(cls, value: str) -> str:
        value = value.strip()
        if not value or not _printable(value):
            raise ValueError("must be non-empty printable text on one line")
        return value

    @field_validator("contact_overrides")
    @classmethod
    def _overrides(cls, value: dict[str, Contact]) -> dict[str, Contact]:
        out: dict[str, Contact] = {}
        for key, contact in value.items():
            name = normalise_domain(str(key))
            if name not in SOURCE_TYPES and not valid_domain(name):
                raise ValueError(f"key {key!r} is neither a source type "
                                 f"({', '.join(SOURCE_TYPES)}) nor a domain like sec.gov")
            out[name] = contact
        return out

    def contact_for(self, host: str, source: str | None = None) -> Contact:
        """The contact for a request: most specific domain override, then the source
        type's override, then the global contact."""
        host = normalise_domain(host)
        while host:
            if host in self.contact_overrides and host not in SOURCE_TYPES:
                return self.contact_overrides[host]
            _, dot, host = host.partition(".")
            if not dot:
                break
        if source and source in self.contact_overrides:
            return self.contact_overrides[source]
        return self.contact

    def user_agent_for(self, host: str, source: str | None = None) -> str:
        contact = self.contact_for(host, source)
        return f"{self.user_agent} {contact.comment()}" if contact.is_set() else self.user_agent


DEFAULTS: dict[str, Any] = FetchConfig().model_dump()


class ConfigView:
    """Typed view of tectum_common's ModuleConfig. Call it to get the current FetchConfig."""

    def __init__(self, source: ModuleConfig) -> None:
        self.source = source
        self.error: str | None = None
        self._seen: Any = None
        self._current = FetchConfig()
        self()

    def __call__(self) -> FetchConfig:
        raw = self.source.value
        if raw is not self._seen:  # ModuleConfig builds a new dict whenever anything changes
            self._seen = raw
            try:
                self._current = FetchConfig.model_validate(raw)
                self.error = None
            except ValueError as exc:
                self.error = "; ".join(
                    f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5]  # type: ignore[attr-defined]
                ) if hasattr(exc, "errors") else str(exc)[:300]
                log.error("invalid fetch config; keeping the previous one",
                          extra={"reason": self.error})
        return self._current


def config_view(environ: Mapping[str, str] | None = None) -> ConfigView:
    """Defaults + environment overrides; core's section is applied later by the runtime."""
    return ConfigView(ModuleConfig(MODULE, DEFAULTS, environ))


@dataclass(frozen=True)
class Env:
    port: int = 4730
    model_api_key: str = ""
    migrations_dir: str = ""


def load_env(environ: Mapping[str, str] | None = None) -> Env:
    """Read process settings. Raises MissingSetting naming the absent variable."""
    environ = os.environ if environ is None else environ
    require_secret("TECTUM_MODULE_SECRET", environ)
    view = config_view(environ)
    if view.error:
        raise RuntimeError(f"invalid TECTUM_FETCH__ override: {view.error}")
    return Env(
        port=env_int("TECTUM_FETCH_PORT", 4730, environ),
        model_api_key=environ.get("TECTUM_FETCH_INTENT_MODEL_API_KEY") or "",
        migrations_dir=environ.get("TECTUM_MIGRATIONS_DIR") or str(MIGRATIONS_DIR),
    )


__all__ = ["ConfigView", "Contact", "Env", "FetchConfig", "MissingSetting", "config_view", "load_env"]
