"""Test helpers: a scripted model endpoint and stand-ins for the peer modules. No network."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

import httpx
from tectum_common import tokens

from . import analysis, prompts
from .config import ConfigView, config_view
from .llm import ModelInfo

REPO = Path(__file__).resolve().parents[3]
DB_HOST = os.environ.get("TECTUM_TEST_DB_HOST", "")
# Not credentials: fixed fakes for a database that exists only while the tests run.
MODULE_SECRET = "itest-reason-secret-" + "r" * 40
DB_ENV = {"DATABASE_HOST": DB_HOST or "127.0.0.1", "DATABASE_PORT": "5432" if DB_HOST else "1",
          "DATABASE_NAME": "tectum"}
BASE_ENV = {**DB_ENV, "TECTUM_MODULE_SECRET": MODULE_SECRET, "CORE_URL": "http://core.test"}
ENDPOINT = {"name": "local", "kind": "ollama", "url": "http://models.test:11434"}


def lineup_env(contributors: list[Any] | None = None, synthesis: Any = "", budget: float = 24,
               embed: bool = True, **limits: Any) -> dict[str, str]:
    """reason.models as an environment override: the lineup without core. ``limits`` are
    further keys of the section (gpu_total_gb, max_model_gb, keep_alive)."""
    models: dict[str, Any] = {"endpoints": [ENDPOINT], "vram_budget_gb": budget,
                              "gpu_total_gb": 1000,   # roomy unless a test says otherwise
                              "max_contributors": 8,  # every model a test names takes part
                              "contributors": contributors or [], "synthesis": synthesis, **limits}
    if embed:
        models["embed"] = {"endpoint": "local", "model": "fake-embed"}
    # contributor_count 5: every model a test lists (up to five) is a default contributor
    return {"TECTUM_REASON__MODELS": json.dumps(models), "TECTUM_REASON__POLL_S": "0.5",
            "TECTUM_REASON__CONTRIBUTOR_COUNT": "5"}


def make_config(**overrides: str) -> ConfigView:
    return config_view(dict(overrides))


def test_token(sub: str = "tests", aud: str = "reason", secret: str = MODULE_SECRET,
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


def model(name: str, size_gb: float | None = 5.0, family: str = "", *, local: bool = True,
          kind: str = "ollama") -> ModelInfo:
    return ModelInfo(name=name, endpoint="local", kind=kind, url=ENDPOINT["url"], size_gb=size_gb,
                     family=family or name.split(":")[0], local=local)


_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def numbers_differ(claims: list[str]) -> list[list[int]]:
    """Default judge: two claims contradict when they are the same sentence with different
    numbers in it ("opened in 1932" against "opened in 1937")."""
    pairs = []
    for i in range(len(claims)):
        for j in range(i + 1, len(claims)):
            a, b = claims[i], claims[j]
            if (_NUMBER.sub("#", a).lower() == _NUMBER.sub("#", b).lower()
                    and _NUMBER.findall(a) != _NUMBER.findall(b)):
                pairs.append([i + 1, j + 1])
    return pairs


class FakeModelServer:
    """Stands in for an Ollama endpoint. ``answers`` maps a model name to what it says as a
    contributor: a string, or an exception to raise (a model that is down). The same models
    also serve the module's own prompts: claim extraction returns the sentences of the text,
    the judge applies ``judge`` (default: numbers_differ), synthesis echoes the claim table.
    Set ``up = False`` to make the whole endpoint unreachable."""

    def __init__(self, answers: dict[str, Any], *, sizes: dict[str, float] | None = None,
                 judge: Callable[[list[str]], list[list[int]]] = numbers_differ,
                 broken: set[str] | None = None) -> None:
        self.answers = answers
        self.sizes = sizes or {}
        self.judge = judge
        self.broken = broken or set()   # roles that fail: "claims", "judge", "synthesis", "embed"
        self.up = True
        self.calls: list[tuple[str, str]] = []            # (role, model)
        self.contributor_messages: dict[str, list[dict[str, str]]] = {}
        self.synthesis_prompt = ""
        self.synthesis_text: str | None = None            # set to make the synthesis say this
        self.resident: dict[str, float] = {}              # /api/ps: {model: GB held in memory}
        self.ps_up = True                                 # False: /api/ps answers 500
        self.ps_calls = 0
        self.keep_alives: list[Any] = []                  # keep_alive of every chat and embed call
        self.thinks: list[tuple[str, str, Any]] = []      # (role, model, think or "absent") per chat
        self.no_think: set[str] = set()                   # models that answer 400 to a think field
        self.thinking: dict[str, str] = {}                # model -> message.thinking it sends back

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("model host is off")
        path = request.url.path
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.0-fake"})
        if path == "/api/tags":
            models = [{"name": n, "size": int(self.sizes.get(n, 5.0) * 1e9),
                       "details": {"family": n.split(":")[0]}} for n in self.answers]
            models.append({"name": "fake-embed", "size": 300_000_000,
                           "details": {"family": "nomic-bert"}})
            return httpx.Response(200, json={"models": models})
        if path == "/api/ps":
            self.ps_calls += 1
            if not self.ps_up:
                return httpx.Response(500)
            return httpx.Response(200, json={"models": [
                {"name": n, "size": int(gb * 1e9), "size_vram": int(gb * 1e9)}
                for n, gb in self.resident.items()]})
        body = json.loads(request.content)
        if path in ("/api/embed", "/api/chat"):
            self.keep_alives.append(body.get("keep_alive"))
        if path == "/api/embed":
            self.calls.append(("embed", body["model"]))
            if "embed" in self.broken:
                return httpx.Response(500)
            return httpx.Response(200, json={"embeddings": [
                analysis.lexical_vector(t, 64) for t in body["input"]]})
        if path != "/api/chat":
            return httpx.Response(404)
        name, messages = body["model"], body["messages"]
        system, user = messages[0]["content"], messages[-1]["content"]
        role = {prompts.CLAIMS_SYSTEM: "claims", prompts.JUDGE_SYSTEM: "judge",
                prompts.SYNTHESIS_SYSTEM: "synthesis"}.get(system, "contributor")
        self.calls.append((role, name))
        self.thinks.append((role, name, body.get("think", "absent")))
        if name in self.no_think and "think" in body:
            return httpx.Response(400, json={"error": f'"{name}" does not support thinking'})
        if role in self.broken:
            return httpx.Response(500)
        if role == "claims":
            text = user.split("<text>\n", 1)[1].rsplit("\n</text>", 1)[0]
            content = json.dumps(analysis.sentence_claims(text, 40))
        elif role == "judge":
            claims = [line.split(". ", 1)[1] for line in user.splitlines()[1:] if ". " in line]
            content = json.dumps(self.judge(claims))
        elif role == "synthesis":
            self.synthesis_prompt = user
            content = self.synthesis_text or (
                "SYNTHESIS FROM TABLE\n" + user.split("Claim table:\n", 1)[1])
        else:
            self.contributor_messages[name] = messages
            answer = self.answers.get(name)
            if isinstance(answer, Exception):
                raise answer
            if answer is None:
                return httpx.Response(404, json={"error": f"model '{name}' not found"})
            content = answer
        message = {"content": content}
        if name in self.thinking:
            message["thinking"] = self.thinking[name]
        return httpx.Response(200, json={"message": message,
                                         "prompt_eval_count": 10, "eval_count": 20})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


class FakePeers:
    """Stands in for the fetch and memory modules."""

    def __init__(self, *, intent: str | None = "reference", needs_quorum: bool = True,
                 memory_hit: dict[str, Any] | None = None, context: str | None = None) -> None:
        self.intent, self.needs_quorum = intent, needs_quorum
        self.memory_hit = memory_hit
        self.context = context          # None = fetch unreachable
        self.remembered: list[dict[str, Any]] = []
        self.grounded: list[tuple[str, str]] = []
        self.memory_up = True

    async def classify(self, question: str) -> dict[str, Any] | None:
        if self.intent is None:
            return None
        return {"intent": self.intent, "needs_quorum": self.needs_quorum}

    async def recall(self, question: str) -> dict[str, Any] | None:
        return self.memory_hit

    async def ground(self, question: str, mode: str, wait_s: float) -> dict[str, Any] | None:
        self.grounded.append((question, mode))
        if self.context is None:
            return None
        return {"request_id": 77, "context": self.context, "document_ids": [5, 6]}

    async def remember(self, body: dict[str, Any]) -> int | None:
        if not self.memory_up:
            return None
        self.remembered.append(body)
        return 900 + len(self.remembered)
