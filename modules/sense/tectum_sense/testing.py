"""Test helpers. Database helpers talk to the throwaway Postgres of `make test-db`."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tectum_common import tokens

from .config import ConfigView, config_view

REPO = Path(__file__).resolve().parents[3]
DB_HOST = os.environ.get("TECTUM_TEST_DB_HOST", "")
# Not credentials: fixed fakes for a database that exists only while the tests run.
MODULE_SECRET = "itest-sense-secret-" + "s" * 40
DB_ENV = {"DATABASE_HOST": DB_HOST or "127.0.0.1", "DATABASE_PORT": "5432" if DB_HOST else "1",
          "DATABASE_NAME": "tectum"}
BASE_ENV = {**DB_ENV, "TECTUM_MODULE_SECRET": MODULE_SECRET, "CORE_URL": "http://core.test"}


def make_config(**overrides: str) -> ConfigView:
    return config_view(dict(overrides))


def test_token(sub: str = "tests", aud: str = "sense", secret: str = MODULE_SECRET,
               ttl_s: int = 60) -> str:
    """A token as core issues it: signed with a key derived from the audience's secret."""
    return tokens.issue(tokens.derive_signing_key(secret), sub, aud, ttl_s=ttl_s)[0]


test_token.__test__ = False  # a helper, not a test


def superuser_kwargs() -> dict[str, Any]:
    env_file = Path(os.environ.get("TECTUM_TEST_ENV_FILE") or REPO / ".env")  # scripts/ci.sh: a temp .env
    for line in env_file.read_text().splitlines():
        if line.startswith("TECTUM_DB_PASSWORD="):
            return {"host": DB_HOST, "port": 5432, "dbname": "tectum", "user": "tectum",
                    "password": line.partition("=")[2].strip(), "connect_timeout": 5}
    raise RuntimeError("TECTUM_DB_PASSWORD not found in .env (run ./tectum init)")


def admin_exec(sql: str, params: Any = None) -> list[tuple] | None:
    import psycopg

    with psycopg.connect(autocommit=True, **superuser_kwargs()) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else None
