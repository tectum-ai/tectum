"""The `gateway:` section of tectum.yaml, parsed and checked.

Nothing here raises on bad input: an unusable entry is dropped and described in
`problems` (shown on /status), so one typo cannot take the gateway down. Secrets
never live in tectum.yaml; an entry names the environment variable that holds
one (`key_env`, `headers_env`, `password_env`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .connectors.tls import normalise_fingerprint

NAME_RE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")  # no "__": that separates target from tool
KINDS = ("mcp", "rest", "openapi", "ssh", "synology", "homeassistant")
# Header names that carry a credential: these come from headers_env, never static_headers.
SECRET_HEADER = re.compile(r"auth|cookie|key|token|secret|password", re.IGNORECASE)
CREDENTIAL_ENVS = ("headers_env", "password_env", "username_env", "token_env")
RESERVED_LABELS = {"master", "anonymous"}
MIN_KEY_CHARS = 24

DEFAULTS: dict[str, Any] = {
    "rate_limit_rpm": 120,
    "breaker": {"threshold": 3, "reset_s": 30},
    "call_timeout_s": 60,
    "timeouts": {},
    "registry_poll_s": 10,
    "tools_refresh_s": 60,
    "keys": [],
    "access": {"team_domain": "", "audience": "", "allowed_identities": [], "namespaces": []},
    "allowed_hosts": [],
    "allowed_origins": [],
    "external": [],
}

CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rate_limit_rpm": {"type": "integer", "minimum": 1, "default": 120,
                           "description": "Calls per minute allowed per caller, per target."},
        "breaker": {
            "type": "object",
            "properties": {
                "threshold": {"type": "integer", "minimum": 1, "default": 3,
                              "description": "Consecutive failures before a target's circuit opens."},
                "reset_s": {"type": "number", "minimum": 1, "default": 30,
                            "description": "Seconds an open circuit waits before one trial call."},
            },
        },
        "call_timeout_s": {"type": "number", "minimum": 1, "default": 60,
                           "description": "Longest a tool call may take, unless `timeouts` or an "
                                          "external target's own `timeout_s` says otherwise."},
        "timeouts": {"type": "object", "additionalProperties": {"type": "number", "minimum": 1},
                     "default": {},
                     "description": "Seconds allowed per target (`reason`) or per tool "
                                    "(`reason__reason_ask`). The tool entry wins over the target's."},
        "registry_poll_s": {"type": "number", "minimum": 1, "default": 10,
                            "description": "How often the module list is read from core."},
        "tools_refresh_s": {"type": "number", "minimum": 5, "default": 60,
                            "description": "How often each target's tool list is re-read."},
        "keys": {
            "type": "array",
            "description": "Scoped client keys. The key itself lives in the named environment variable.",
            "items": {
                "type": "object", "required": ["label", "key_env", "namespaces"],
                "properties": {
                    "label": {"type": "string"},
                    "key_env": {"type": "string"},
                    "namespaces": {"type": "array", "items": {"type": "string"}},
                    "allow_large": {"type": "boolean", "default": False,
                                    "description": "This key may pass allow_large: true to a tool "
                                                   "(models above the size cap). The master key always may."},
                },
            },
        },
        "access": {
            "type": "object",
            "description": "Cloudflare Access assertion verification. Off unless team_domain and audience are set.",
            "properties": {
                "team_domain": {"type": "string"},
                "audience": {"type": "string"},
                "allowed_identities": {"type": "array", "items": {"type": "string"}},
                "namespaces": {"type": "array", "items": {"type": "string"},
                               "description": "Limit Access callers to these targets. Empty = all."},
            },
        },
        "allowed_hosts": {"type": "array", "items": {"type": "string"},
                          "description": "If set, only these Host headers are served on /mcp."},
        "allowed_origins": {"type": "array", "items": {"type": "string"}},
        "external": {
            "type": "array",
            "description": "Targets that are not Tectum modules: mcp, rest, openapi, ssh, synology or homeassistant.",
            "items": {"type": "object", "required": ["name"],
                      "properties": {"name": {"type": "string"},
                                     "kind": {"type": "string", "enum": list(KINDS), "default": "mcp"}}},
        },
    },
}


@dataclass(frozen=True)
class ScopedKey:
    label: str
    key: str = field(repr=False)
    namespaces: frozenset[str]
    allow_large: bool = False   # may this key ask a tool for models above the size cap


@dataclass(frozen=True)
class AccessSettings:
    team_domain: str = ""
    audience: str = ""
    allowed_identities: frozenset[str] = frozenset()
    namespaces: frozenset[str] | None = None  # None = every target

    @property
    def enabled(self) -> bool:
        return bool(self.team_domain and self.audience)

    @property
    def issuer(self) -> str:
        return f"https://{self.team_domain}"

    @property
    def jwks_url(self) -> str:
        return f"https://{self.team_domain}/cdn-cgi/access/certs"


@dataclass(frozen=True)
class ExternalSpec:
    name: str
    kind: str
    options: dict[str, Any] = field(compare=True, repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)  # resolved from headers_env
    password: str | None = field(default=None, repr=False)             # resolved from password_env
    username: str | None = field(default=None, repr=False)             # resolved from username_env
    token: str | None = field(default=None, repr=False)                # resolved from token_env


@dataclass(frozen=True)
class GatewaySettings:
    rate_limit_rpm: int = 120
    breaker_threshold: int = 3
    breaker_reset_s: float = 30.0
    call_timeout_s: float = 60.0
    # (name, seconds): name is a target or <target>__<tool>. A tuple so the settings hash.
    timeouts: tuple[tuple[str, float], ...] = ()
    registry_poll_s: float = 10.0
    tools_refresh_s: float = 60.0
    keys: tuple[ScopedKey, ...] = ()
    access: AccessSettings = AccessSettings()
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    external: tuple[ExternalSpec, ...] = ()
    problems: tuple[str, ...] = ()


def _number(value: Any, default: float, minimum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        return default
    return value


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if isinstance(v, (str, int)) and str(v).strip()]


def parse(raw: Mapping[str, Any] | None, environ: Mapping[str, str], master_key: str = "") -> GatewaySettings:
    raw = raw if isinstance(raw, Mapping) else {}
    problems: list[str] = []

    def entries(key: str) -> list[Any]:
        value = raw.get(key)
        if value is None or isinstance(value, list):
            return value or []
        problems.append(f"{key}: must be a list")
        return []

    breaker = raw.get("breaker") if isinstance(raw.get("breaker"), Mapping) else {}

    # -- scoped keys ---------------------------------------------------------------
    keys: list[ScopedKey] = []
    for i, item in enumerate(entries("keys")):
        where = f"keys[{i}]"
        if not isinstance(item, Mapping):
            problems.append(f"{where}: not a mapping")
            continue
        label = str(item.get("label") or "").strip()
        env_name = str(item.get("key_env") or "").strip()
        namespaces = frozenset(_strings(item.get("namespaces")))
        if "key" in item:
            problems.append(f"{where}: put the key in an environment variable and name it with key_env")
            continue
        if not label or label in RESERVED_LABELS or ":" in label or any(k.label == label for k in keys):
            problems.append(f"{where}: label missing, reserved or already used")
            continue
        if not env_name:
            problems.append(f"{where} ({label}): key_env is required")
            continue
        value = (environ.get(env_name) or "").strip()
        if len(value) < MIN_KEY_CHARS:
            problems.append(f"{where} ({label}): ${env_name} is unset or shorter than {MIN_KEY_CHARS} characters")
            continue
        if value == master_key or any(k.key == value for k in keys):
            problems.append(f"{where} ({label}): ${env_name} repeats another key")
            continue
        if not namespaces:
            problems.append(f"{where} ({label}): namespaces is empty, so the key could reach nothing")
            continue
        keys.append(ScopedKey(label, value, namespaces, item.get("allow_large") is True))

    # -- Cloudflare Access ---------------------------------------------------------
    acc = raw.get("access") if isinstance(raw.get("access"), Mapping) else {}
    team = str(acc.get("team_domain") or "").strip().lower()
    team = team.removeprefix("https://").removeprefix("http://").strip("/")
    audience = str(acc.get("audience") or "").strip()
    identities = frozenset(i.lower() for i in _strings(acc.get("allowed_identities")))
    acc_ns = frozenset(_strings(acc.get("namespaces"))) or None
    if bool(team) != bool(audience):
        problems.append("access: team_domain and audience must both be set; Access stays off")
        team = audience = ""
    if team and not identities:
        problems.append("access: allowed_identities is empty, so every assertion will be refused")
    access = AccessSettings(team, audience, identities, acc_ns)

    # -- external targets ----------------------------------------------------------
    external: list[ExternalSpec] = []
    for i, item in enumerate(entries("external")):
        where = f"external[{i}]"
        if not isinstance(item, Mapping):
            problems.append(f"{where}: not a mapping")
            continue
        name = str(item.get("name") or "").strip()
        kind = str(item.get("kind") or "mcp").strip().lower()
        if not NAME_RE.match(name) or name in ("core", "gateway"):
            problems.append(f"{where}: name must match [a-z][a-z0-9_]* without a double underscore")
            continue
        if any(e.name == name for e in external):
            problems.append(f"{where} ({name}): name already used")
            continue
        if kind not in KINDS:
            problems.append(f"{where} ({name}): kind must be one of {', '.join(KINDS)}")
            continue
        if item.get("enabled") is False:
            continue
        if any(k in item for k in ("headers", "password", "auth_key", "token", "username")):
            problems.append(f"{where} ({name}): credentials go in environment variables "
                            "(headers_env, username_env, password_env, token_env), not in tectum.yaml")
            continue
        # A credential goes over a verified connection or, if someone wrote it down, not at all.
        insecure = item.get("allow_insecure") is True
        carries = [k for k in CREDENTIAL_ENVS if item.get(k)]
        plain = [k for k in ("url", "spec_url") if str(item.get(k) or "").lower().startswith("http://")]
        if carries and plain and not insecure:
            problems.append(f"{where} ({name}): {carries[0]} would send a credential over plain http; "
                            "use https (with tls_fingerprint or ca_file for a certificate the system does "
                            "not trust) or set allow_insecure: true; target left off")
            continue
        if item.get("verify_tls") is False and not insecure:
            problems.append(f"{where} ({name}): verify_tls: false needs allow_insecure: true; pin the "
                            "certificate with tls_fingerprint instead; target left off")
            continue
        if item.get("tls_fingerprint") is not None:
            try:
                normalise_fingerprint(item["tls_fingerprint"])
            except ValueError as exc:
                problems.append(f"{where} ({name}): {exc}; target left off")
                continue
        static = item.get("static_headers")
        if static is not None and not (
                isinstance(static, Mapping)
                and all(isinstance(k, str) and isinstance(v, str) for k, v in static.items())):
            problems.append(f"{where} ({name}): static_headers must map header names to strings")
            continue
        secretish = [k for k in (static or {}) if SECRET_HEADER.search(k)]
        if secretish:
            problems.append(f"{where} ({name}): static_headers.{secretish[0]} looks like a credential; "
                            "put it in headers_env")
            continue
        headers: dict[str, str] = {}
        missing = None
        hdr_env = item.get("headers_env") if isinstance(item.get("headers_env"), Mapping) else {}
        for header, env_name in hdr_env.items():
            value = environ.get(str(env_name)) or ""
            if not value:
                missing = str(env_name)
                break
            headers[str(header)] = value
        if missing:
            problems.append(f"{where} ({name}): ${missing} is not set; target left off")
            continue
        password = None
        if item.get("password_env"):
            password = environ.get(str(item["password_env"])) or None
            if password is None:
                problems.append(f"{where} ({name}): ${item['password_env']} is not set; target left off")
                continue
        named: dict[str, str | None] = {}
        for key in ("username_env", "token_env"):
            named[key] = None
            if item.get(key):
                named[key] = environ.get(str(item[key])) or None
                if named[key] is None:
                    missing = str(item[key])
                    break
        if missing:
            problems.append(f"{where} ({name}): ${missing} is not set; target left off")
            continue
        options = {k: v for k, v in item.items()
                   if k not in ("name", "kind", "enabled", *CREDENTIAL_ENVS)}
        external.append(ExternalSpec(name, kind, options, headers, password,
                                     named["username_env"], named["token_env"]))

    # -- timeouts ------------------------------------------------------------------
    # Precedence, most specific first: timeouts[<target>__<tool>], timeouts[<target>],
    # an external target's own timeout_s, call_timeout_s.
    timeouts: dict[str, float] = {}
    for spec in external:
        own = spec.options.get("timeout_s")
        if not isinstance(own, bool) and isinstance(own, (int, float)) and own >= 1:
            timeouts[spec.name] = float(own)
    listed = raw.get("timeouts")
    if listed is not None and not isinstance(listed, Mapping):
        problems.append("timeouts: must be a mapping of target or target__tool to seconds")
        listed = {}
    for key, value in (listed or {}).items():
        name = str(key)
        target, _, tool = name.partition("__")
        if not NAME_RE.match(target) or ("__" in name and not tool):
            problems.append(f"timeouts.{name}: not a target or <target>__<tool> name; ignored")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1:
            problems.append(f"timeouts.{name}: must be a number of seconds, 1 or more; ignored")
        else:
            timeouts[name] = float(value)

    return GatewaySettings(
        timeouts=tuple(sorted(timeouts.items())),
        rate_limit_rpm=int(_number(raw.get("rate_limit_rpm"), 120, 1)),
        breaker_threshold=int(_number(breaker.get("threshold"), 3, 1)),
        breaker_reset_s=float(_number(breaker.get("reset_s"), 30.0, 1)),
        call_timeout_s=float(_number(raw.get("call_timeout_s"), 60.0, 1)),
        registry_poll_s=float(_number(raw.get("registry_poll_s"), 10.0, 1)),
        tools_refresh_s=float(_number(raw.get("tools_refresh_s"), 60.0, 5)),
        keys=tuple(keys),
        access=access,
        allowed_hosts=tuple(_strings(raw.get("allowed_hosts"))),
        allowed_origins=tuple(_strings(raw.get("allowed_origins"))),
        external=tuple(external),
        problems=tuple(problems),
    )
