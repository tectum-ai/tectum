"""Environment handling: required settings fail at boot with the variable named."""

from __future__ import annotations

import os
from collections.abc import Mapping


class MissingSetting(RuntimeError):
    """A required environment variable is absent or empty."""

    def __init__(self, name: str, hint: str | None = None):
        super().__init__(f"required setting {name} is not set" + (f": {hint}" if hint else ""))
        self.name = name


class BadSetting(RuntimeError):
    """An environment variable is set to something unusable. The message never holds the value."""

    def __init__(self, name: str, problem: str):
        super().__init__(f"setting {name} {problem}")
        self.name = name


def require_env(name: str, environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    value = (env.get(name) or "").strip()
    if not value:
        raise MissingSetting(name)
    return value


def env_int(name: str, default: int, environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"setting {name} must be an integer") from None
