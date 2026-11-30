"""Rules for using a model host that Tectum shares with other work.

A model server is rarely Tectum's alone: other programs keep models in its
memory, and loading one more can push theirs out. So every module that calls a
model follows the same rules, and this file is where they live:

* A model is used only when it is named in the configuration or a request. Nothing
  is picked from what the server happens to have, with one owner-approved exception:
  reason's default contributors when ``models.contributors`` is empty are the
  smallest models that fit on one GPU card (reason's ``planner.defaults``).
* A named model larger than the caller's size cap is refused unless its entry
  says ``allow_large: true``. The cap is per client: ``models.clients.<name>`` may
  give a client its own ``max_model_gb`` (and ``allow_large``, a ``priority``,
  ``exclusive_allowed`` and the times it expects the host); ``models.max_model_gb``
  is the cap of every client that has no profile.
* Every request to an Ollama server carries ``keep_alive`` from the
  configuration, so a model Tectum loaded leaves again soon after.
* Before loading, the server's resident models are read (``/api/ps``); what is
  already resident may be used, and a load that would not fit beside the rest
  is not attempted (the reason module does this per batch).

Everything here is pure or takes an httpx client; nothing loads, unloads, pulls
or deletes a model.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_MODEL_GB = 16.0
DEFAULT_KEEP_ALIVE = "2m"
_DURATION = re.compile(r"^\d+(\.\d+)?(ms|s|m|h)$")
_SIZE_TTL_S = 300.0


PRIORITIES = ("interactive", "normal", "background")   # first goes first


@dataclass(frozen=True)
class ClientProfile:
    """What one client of the model host may do (``models.clients.<name>``). A client is
    whoever asks: a module, or another program that holds a Tectum module secret."""

    name: str
    max_model_gb: float = DEFAULT_MAX_MODEL_GB
    allow_large: bool = False          # every model this client names may exceed the cap
    priority: str | None = None        # the highest priority this client may ask for; None = any
    exclusive_allowed: bool = False    # may it ask for the whole host
    schedule: tuple[dict[str, Any], ...] = ()   # when it expects the host; information only
    listed: bool = False               # False: no profile, these are the defaults

    def refusal(self, model: str, size_gb: float | None, entry_allows: bool = False) -> str | None:
        return size_refusal(model, size_gb, self.max_model_gb, self.allow_large or entry_allows)

    def clamp_priority(self, wanted: Any) -> str:
        """The priority this client gets: what it asked for (normal when it does not say),
        but no higher than its profile allows."""
        if wanted not in PRIORITIES:
            wanted = "normal"
        if self.priority is None:
            return wanted
        return PRIORITIES[max(PRIORITIES.index(wanted), PRIORITIES.index(self.priority))]


def client_profile(models_section: Any, name: str) -> ClientProfile:
    """The profile of client `name`, or the defaults (the section's own ``max_model_gb``)."""
    section = models_section if isinstance(models_section, Mapping) else {}
    default_cap = max_model_gb_value(section.get("max_model_gb"))
    clients = section.get("clients")
    raw = clients.get(name) if isinstance(clients, Mapping) else None
    if not isinstance(raw, Mapping):
        return ClientProfile(name=name, max_model_gb=default_cap)
    schedule = tuple(dict(item) for item in raw.get("schedule") or []
                     if isinstance(item, Mapping) and isinstance(item.get("cron"), str))
    return ClientProfile(
        name=name,
        max_model_gb=max_model_gb_value(raw["max_model_gb"]) if raw.get("max_model_gb") is not None
        else default_cap,
        allow_large=raw.get("allow_large") is True,
        priority=raw["priority"] if raw.get("priority") in PRIORITIES else None,
        exclusive_allowed=raw.get("exclusive_allowed") is True,
        schedule=schedule,
        listed=True,
    )


def keep_alive_value(raw: Any) -> str | int:
    """A keep_alive Ollama accepts: a duration such as "2m", or whole seconds.
    Anything else, and anything negative (which would mean "keep forever"), gives the default."""
    if isinstance(raw, bool):
        return DEFAULT_KEEP_ALIVE
    if isinstance(raw, (int, float)):
        return int(raw) if raw >= 0 else DEFAULT_KEEP_ALIVE
    if isinstance(raw, str):
        text = raw.strip().lower()
        if _DURATION.match(text):
            return text
        if text.isdigit():
            return int(text)
    return DEFAULT_KEEP_ALIVE


THINK_LEVELS = ("low", "medium", "high")


def think_value(raw: Any) -> bool | str | None:
    """A ``think`` setting Ollama accepts: true, false, or a level (low | medium | high, for
    the models that take one). None when `raw` is none of these: the caller's default applies."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("true", "on", "yes"):
            return True
        if text in ("false", "off", "no"):
            return False
        if text in THINK_LEVELS:
            return text
    return None


def max_model_gb_value(raw: Any) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_MODEL_GB
    return value if value > 0 else DEFAULT_MAX_MODEL_GB


def same_model(a: str, b: str) -> bool:
    """``qwen3`` and ``qwen3:latest`` are the same model."""
    return a == b or f"{a}:latest" == b or a == f"{b}:latest"


def _gb(value: Any) -> float | None:
    return round(value / 1e9, 2) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value > 0 else None


def model_size_gb(tags: Any, model: str) -> float | None:
    """The file size of `model` in an Ollama ``/api/tags`` reply; None when it is not
    listed or its size is not given."""
    for item in (tags.get("models") if isinstance(tags, Mapping) else None) or []:
        if isinstance(item, Mapping) and isinstance(item.get("name"), str) \
                and same_model(item["name"], model):
            return _gb(item.get("size"))
    return None


def model_entry(entry: Any) -> tuple[str, bool]:
    """A model entry of the models section: ``name`` or ``{model: name, allow_large: true}``.
    ("", False) when it is neither."""
    if isinstance(entry, str):
        return entry.strip(), False
    if isinstance(entry, Mapping):
        name = entry.get("model") or entry.get("name")
        return (str(name).strip() if name else ""), entry.get("allow_large") is True
    return "", False


def size_refusal(model: str, size_gb: float | None, max_gb: float, allow_large: bool) -> str | None:
    """Why `model` may not be used, or None when it may. An unknown size is not refused here."""
    if allow_large or size_gb is None or size_gb <= max_gb:
        return None
    return (f"{model} is {size_gb:g} GB, over models.max_model_gb ({max_gb:g}); "
            "set allow_large: true on its entry to use it")


def resident_models(ps: Any) -> dict[str, float]:
    """{model: GB held in memory} from an Ollama ``/api/ps`` reply. ``size_vram`` when the
    server gives it, else ``size``; a resident model of unknown size counts as 0."""
    out: dict[str, float] = {}
    for item in (ps.get("models") if isinstance(ps, Mapping) else None) or []:
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            continue
        held = _gb(item.get("size_vram"))
        if held is None:
            held = _gb(item.get("size")) or 0.0
        out[item["name"]] = held
    return out


def is_resident(model: str, resident: Mapping[str, float]) -> bool:
    return any(same_model(model, name) for name in resident)


def endpoint_policy(endpoint: Any) -> tuple[float, str | int]:
    """(max_model_gb, keep_alive) carried by a resolved endpoint object. Core copies both
    from the ``models`` section into every endpoint it resolves; without core the defaults apply."""
    ep = endpoint if isinstance(endpoint, Mapping) else {}
    return max_model_gb_value(ep.get("max_model_gb")), keep_alive_value(ep.get("keep_alive", DEFAULT_KEEP_ALIVE))


def endpoint_allows_large(endpoint: Any) -> bool:
    """True when the client this endpoint was resolved for has ``allow_large`` in its profile."""
    return isinstance(endpoint, Mapping) and endpoint.get("allow_large") is True


class SizeGate:
    """Checks one named model against the size cap before a module uses it.

    `refusal()` asks the Ollama server what the model weighs (``/api/tags``), remembers
    the answer for five minutes, and returns why the model may not be used, or None.
    It raises whatever the HTTP client raises when the server cannot be asked: the
    caller already treats that as "model host unavailable". A model the server does
    not list is not refused: asking for it fails by itself and loads nothing.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._seen: dict[tuple[str, str], tuple[float, float | None]] = {}
        self.reason: str | None = None   # the last refusal, for /health

    def size_gb(self, url: str, model: str) -> float | None:
        """The model's file size as last read, or None when it was never read or not given."""
        cached = self._seen.get((url, model))
        return cached[1] if cached is not None else None

    async def refusal(self, client: Any, *, kind: str, url: str, model: str, max_gb: float,
                      allow_large: bool, headers: Mapping[str, str] | None = None) -> str | None:
        if kind != "ollama" or allow_large:
            # Another kind of endpoint does not say what a model weighs and runs it elsewhere.
            self.reason = None
            return None
        key = (url, model)
        cached = self._seen.get(key)
        if cached is not None and self._clock() - cached[0] < _SIZE_TTL_S:
            size = cached[1]
        else:
            resp = await client.get(f"{url}/api/tags", headers=dict(headers or {}))
            resp.raise_for_status()
            size = model_size_gb(resp.json(), model)
            self._seen[key] = (self._clock(), size)
        self.reason = size_refusal(model, size, max_gb, allow_large)
        return self.reason
