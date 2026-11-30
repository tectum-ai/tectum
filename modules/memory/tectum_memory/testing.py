"""Test helpers: a fake embedding endpoint and token minting. No network."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

import httpx
from tectum_common import tokens

from .config import ConfigView, config_view

REPO = Path(__file__).resolve().parents[3]
DB_HOST = os.environ.get("TECTUM_TEST_DB_HOST", "")
# Not credentials: fixed fakes for a database that exists only while the tests run.
MODULE_SECRET = "itest-memory-secret-" + "m" * 40
DB_ENV = {"DATABASE_HOST": DB_HOST or "127.0.0.1", "DATABASE_PORT": "5432" if DB_HOST else "1",
          "DATABASE_NAME": "tectum"}
BASE_ENV = {**DB_ENV, "TECTUM_MODULE_SECRET": MODULE_SECRET, "CORE_URL": "http://core.test"}
# memory.embed as core serves it: the endpoint name already resolved to an object.
EMBED_ON = {
    "TECTUM_MEMORY__EMBED__ENDPOINT":
        '{"name": "local", "kind": "ollama", "url": "http://embed.test:11434"}',
    "TECTUM_MEMORY__EMBED__MODEL": "fake-embed",
}
_STOP = set("a an and are as at be by do does for how in is it of on or the to what when "
            "where which who why with".split())


def make_config(**overrides: str) -> ConfigView:
    return config_view(dict(overrides))


def test_token(sub: str = "tests", aud: str = "memory", secret: str = MODULE_SECRET,
               ttl_s: int = 60) -> str:
    """A token as core issues it: signed with a key derived from the audience's secret."""
    return tokens.issue(tokens.derive_signing_key(secret), sub, aud, ttl_s=ttl_s)[0]


test_token.__test__ = False  # a helper, not a test


def superuser_kwargs() -> dict[str, Any]:
    """Connection settings for the throwaway database's superuser (password from .env)."""
    env_file = Path(os.environ.get("TECTUM_TEST_ENV_FILE") or REPO / ".env")  # scripts/ci.sh: a temp .env
    for line in env_file.read_text().splitlines():
        if line.startswith("TECTUM_DB_PASSWORD="):
            return {"host": DB_HOST, "port": 5432, "dbname": "tectum", "user": "tectum",
                    "password": line.partition("=")[2].strip(), "connect_timeout": 5}
    raise RuntimeError("TECTUM_DB_PASSWORD not found in .env (run ./tectum init)")


def admin_exec(sql: str, params: Any = None) -> list[tuple] | None:
    """Run one statement as the superuser. For test setup only."""
    import psycopg

    with psycopg.connect(autocommit=True, **superuser_kwargs()) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else None


def fake_vector(text: str, dims: int = 64) -> list[float]:
    """Bag of words hashed into `dims` buckets: texts sharing words get close vectors."""
    vector = [0.0] * dims
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word not in _STOP:
            vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % dims] += 1.0
    if not any(vector):
        vector[0] = 1.0
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector]


class FakeEmbedServer:
    """Stands in for an Ollama embedding endpoint. Flip ``up`` to simulate the host going off."""

    def __init__(self, dims: int = 64, sizes: dict[str, float] | None = None) -> None:
        self.up = True
        self.dims = dims
        self.calls: list[str] = []
        self.sizes = sizes if sizes is not None else {"fake-embed": 0.3}   # /api/tags, in GB
        self.tags_calls = 0
        self.keep_alives: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("embedding host is off")
        if request.url.path == "/api/tags":
            self.tags_calls += 1
            return httpx.Response(200, json={"models": [
                {"name": name, "size": int(gb * 1e9)} for name, gb in self.sizes.items()]})
        body = json.loads(request.content)
        self.keep_alives.append(body.get("keep_alive"))
        self.calls.append(body.get("input") or body.get("prompt") or "")
        return httpx.Response(200, json={"embeddings": [fake_vector(self.calls[-1], self.dims)]})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def with_tags(handler, sizes: dict[str, float] | None = None, seen: list[str] | None = None):
    """Wrap a model-server handler so it also answers Ollama's GET /api/tags (what is
    installed and how large, in GB). The module reads it for the size cap before it uses
    a model. Paths of tags requests are appended to ``seen``."""
    def wrapped(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            if seen is not None:
                seen.append(request.url.path)
            return httpx.Response(200, json={"models": [
                {"name": name, "size": int(gb * 1e9)} for name, gb in (sizes or {}).items()]})
        return handler(request)
    return wrapped
