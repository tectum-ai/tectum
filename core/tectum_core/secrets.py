"""Module secrets as core sees them: TECTUM_SECRET_<MODULE> in its environment.

A module is enabled when its secret is set. Values are never logged.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping

from tectum_common.manifest import NAME_RE, RESERVED_NAMES
from tectum_common.settings import BadSetting
from tectum_common.siteconfig import secret_problem

PREFIX = "TECTUM_SECRET_"
MIN_SECRET_CHARS = 32


def load_module_secrets(environ: Mapping[str, str], root_key: str) -> dict[str, str]:
    """Return {module name: secret}. Raises BadSetting naming the variable at fault."""
    found: dict[str, str] = {}
    for var in sorted(environ):
        if not var.startswith(PREFIX):
            continue
        value = (environ[var] or "").strip()
        if not value:
            continue  # declared but empty: module not enabled
        name = var[len(PREFIX):].lower()
        if not NAME_RE.match(name) or name in RESERVED_NAMES:
            raise BadSetting(var, "does not name a valid module")
        problem = secret_problem(value)
        if problem:
            raise BadSetting(var, f"{problem}: run ./tectum init, which generates a strong one")
        if len(value) < MIN_SECRET_CHARS:
            raise BadSetting(var, f"is shorter than {MIN_SECRET_CHARS} characters; run ./tectum init")
        if hmac.compare_digest(value.encode(), root_key.encode()):
            raise BadSetting(var, "must not equal TECTUM_ROOT_KEY")
        for other, other_value in found.items():
            if hmac.compare_digest(value.encode(), other_value.encode()):
                raise BadSetting(var, f"has the same value as {PREFIX}{other.upper()}")
        found[name] = value
    return found


def identify(secrets: Mapping[str, str], credential: str) -> str | None:
    """Which module presented this secret? Compares against every secret, in constant time each."""
    presented = credential.encode()
    match: str | None = None
    for name, secret in secrets.items():
        if hmac.compare_digest(presented, secret.encode()):
            match = name
    return match
