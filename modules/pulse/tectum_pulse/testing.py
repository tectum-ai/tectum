"""A fake Tectum for tests: core, the gateway and the modules pulse reads, behind one
httpx.MockTransport. Nothing touches a network."""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

MODULE_SECRET = "itest-pulse-secret-" + "p" * 40
MASTER_KEY = "master-key-for-tests"     # not a credential: the fake gateway's own
SCOPED_KEY = "scoped-key-for-tests"
ENVIRON = {"TECTUM_MODULE_SECRET": MODULE_SECRET, "CORE_URL": "http://core.test"}

FETCH_SCHEMA = {
    "type": "object",
    "$defs": {"Sources": {"type": "object", "properties": {
        "rss": {"type": "boolean", "default": True}, "web": {"type": "boolean", "default": True}}}},
    "properties": {
        "per_host_rps": {"type": "number", "default": 1.0, "exclusiveMinimum": 0, "maximum": 50,
                         "description": "Requests per second allowed to any one host."},
        "workers": {"type": "integer", "default": 2, "minimum": 0},
        "on_injection": {"type": "string", "enum": ["redact", "flag"], "default": "redact"},
        "obey_robots": {"type": "boolean", "default": True},
        "rss_feeds": {"type": "array", "items": {"type": "string"}, "default": []},
        "user_agent": {"type": "string", "default": "TectumFetch/0.2"},
        "lean_map": {"type": "object", "additionalProperties": {"type": "string"}, "default": {}},
        "sources": {"$ref": "#/$defs/Sources"},
        "intent_model": {"anyOf": [{"type": "object", "properties": {
            "model": {"type": "string", "default": ""},
            "timeout_s": {"type": "number", "default": 6.0}}}, {"type": "null"}]},
    },
}


BUSY = {"busy": True, "holder": "tectum-trade", "purpose": "Tectum Trade research in progress",
        "eta_s": 170, "position": 2, "run_id": 4,
        "message": "Model host busy: Tectum Trade research in progress; back in about 3 min."}

ARBITER_BUSY = {
    "busy": True,
    "message": "Model host busy: Tectum Trade research in progress; back in about 3 min.",
    "cards": [
        {"index": 0, "name": "RTX 4090", "vram_total_mb": 24564, "vram_used_mb": 22900,
         "models": [{"name": "qwen2.5:32b", "vram_mb": 19800}, "nomic-embed-text"]},
        {"index": 1, "name": "<i>RTX 3060</i>", "vram_total_mb": 12288, "vram_used_mb": 6144, "models": []}],
    "external": [{"name": "comfyui", "purpose": "An image-generation job is running", "card": 1,
                  "vram_mb": 6144}],
    "holders": [{"holder": "tectum-trade", "purpose": "Tectum Trade research in progress",
                 "card": 0, "eta_s": 170, "since": "2026-11-14T11:58:00+00:00"}],
    "queue": [{"position": 2, "holder": "reason", "purpose": "Quorum run: <b>bridges</b>", "eta_s": 400,
               "run_id": 4},
              {"position": 1, "holder": "memory", "purpose": "Embedding 12 entries", "eta_s": 170}],
}

AGENT_STATUS = {
    "host": "model-host", "version": "0.1.0", "uptime_s": 7200,
    "memory": {"total_gb": 30.5, "available_gb": 16.0, "used_gb": 14.5, "swap_total_gb": 8.0, "swap_used_gb": 7.7},
    "load": {"1m": 2.1, "5m": 1.5, "15m": 1.2, "cpus": 24},
    "nics": [{"name": "eth0", "state": "UP", "carrier": True, "wireless": False, "speed_mbps": 2500,
              "addresses": ["192.0.2.10/24"], "default_route": False, "subnet_route": False, "watched": True},
             {"name": "wl0", "state": "UP", "carrier": True, "wireless": True, "speed_mbps": None,
              "addresses": ["192.0.2.20/24"], "default_route": True, "subnet_route": True, "watched": False}],
    "watchdog": {"installed": True, "state": "ok", "iface": "eth0", "failures": 0, "steps_this_incident": [],
                 "modes": {"actions": "dry-run", "reboot": "off"}, "age_s": 20, "stale": False},
    "gpus": {"available": True, "cards": [
        {"index": 0, "name": "Fake Small", "total_gb": 12.9, "used_gb": 3.5, "processes": [
            {"pid": 12, "name": "/usr/libexec/desktop", "used_gb": 1.0, "unit": None}]},
        {"index": 1, "name": "Fake <b>Large</b>", "total_gb": 34.2, "used_gb": 33.0, "processes": [
            {"pid": 88, "name": "/usr/lib/ollama/llama-server", "used_gb": 8.4, "unit": "ollama.service"},
            {"pid": 77, "name": "/srv/images/.venv/bin/python", "used_gb": 24.3, "unit": "comfyui.service"}]}]},
    "ollama": {"watched": True, "reachable": True, "models": [
        {"name": "big:31b", "size_gb": 21.0, "vram_gb": 8.4, "cpu_gb": 12.6, "split": True},
        {"name": "embed", "size_gb": 0.3, "vram_gb": 0.3, "cpu_gb": 0.0, "split": False}]},
    "comfyui": {"unit": {"unit": "comfyui.service", "found": True, "active": "active"}, "reachable": True,
                "healthy": True, "running": 0, "pending": 0, "torch_vram_gb": 0.1},
    "units": [{"unit": "ollama.service", "found": True, "active": "active", "sub": "running", "restarts": 0,
               "started": "Sun 2026-11-15 11:08:30 UTC", "memory_gb": 9.1, "memory_max_gb": 16.0},
              {"unit": "earlyoom.service", "found": True, "active": "failed", "sub": "failed", "restarts": 3}],
    "problems": [
        {"id": "split:big:31b", "severity": "red", "title": "Model big:31b runs partly on the CPU",
         "detail": "12.6 of 21.0 GB in system RAM", "unit": "ollama.service"},
        {"id": "swap", "severity": "red", "title": "Swap in heavy use", "detail": "7.7 of 8.0 GB", "unit": None},
        {"id": "wired-routes", "severity": "amber", "title": "eth0 carries no routes", "detail": "",
         "unit": "NetworkManager.service"},
        {"id": "x", "severity": "purple", "title": "ignored: unknown severity"}],
}

AGENT_UNIT = {"unit": "ollama.service",
              "status": {"found": True, "active": "active", "sub": "running", "result": "success", "restarts": 2,
                         "started": "Sun 2026-11-15 11:08:30 UTC", "memory_gb": 9.1, "memory_max_gb": 16.0},
              "journal": [f"2026-11-15T12:00:{i:02d} host ollama[88]: line {i}" for i in range(100)],
              "errors": ["2026-11-15T12:00:05 host ollama[88]: <script>error</script>"]}

# reason's GET /models/picker: every model the host has, only the defaults selected.
PICKER = {
    "models": [
        {"model": "m1", "family": "m", "size_gb": 6.6, "vram_gb": 7.9, "fits_one_gpu": True,
         "over_cap": None, "missing": False, "configured": True, "selected": True},
        {"model": "m2", "family": "g", "size_gb": 8.0, "vram_gb": 9.6, "fits_one_gpu": True,
         "over_cap": None, "missing": False, "configured": True, "selected": True},
        {"model": "big:70b", "family": "q", "size_gb": 42.5, "vram_gb": 51.0, "fits_one_gpu": False,
         "over_cap": "big:70b is 42.5 GB, over models.max_model_gb (16)", "missing": False,
         "configured": False, "selected": False},
        {"model": "<b>new</b>:3b", "family": "n", "size_gb": 2.0, "vram_gb": 2.4, "fits_one_gpu": True,
         "over_cap": None, "missing": False, "configured": False, "selected": False},
        {"model": "small:1b", "family": "s", "size_gb": 1.0, "vram_gb": 1.2, "fits_one_gpu": True,
         "over_cap": None, "missing": False, "configured": False, "selected": False},
        {"model": "gone:7b", "family": "", "size_gb": None, "vram_gb": None, "fits_one_gpu": None,
         "over_cap": None, "missing": True, "configured": True, "selected": False}],
    "selected": ["m1", "m2"], "synthesis": "m2", "synthesis_missing": False,
    "contributors_source": "configured", "synthesis_source": "configured",
    "count": 3, "counts": [1, 3, 5], "max_contributors": 5, "gpu_card_gb": 32,
    "missing": ["gone:7b"], "reasons": [],
    "notes": ["configured but on no endpoint: gone:7b",
              "2 of 3 default contributors selected (reason.contributor_count); pick 1 more, or run with fewer"],
}

ARBITER_IDLE = {"busy": False, "message": "", "holders": [], "external": [], "queue": [],
                "cards": [{"index": 0, "name": "RTX 4090", "vram_total_mb": 24564, "vram_used_mb": 300}]}


def _service(name, instance, url, status="up", health=None, schema=None, version="0.1.0"):
    return {"name": name, "instance": instance, "url": url, "version": version,
            "capabilities": ["cpu"], "status": status,
            "health": health or {"ok": True, "degraded": []},
            "manifest": {"name": name, "config_schema": schema or {}},
            "first_seen": time.time() - 3600, "last_seen": time.time() - 4, "age_s": 4.0}


class World:
    """Switch things off with ``down``; see what pulse asked for in ``requests``."""

    def __init__(self) -> None:
        self.down: set[str] = set()          # host names that refuse connections
        self.jobs_api = False                # core has no /jobs/summary until this is set
        self.garbage: Any = None             # when set, every data reply is this instead
        self.arbiter_state: dict[str, Any] = dict(ARBITER_BUSY)
        self.agent_status: Any = json.loads(json.dumps(AGENT_STATUS))
        self.agent_unit: Any = json.loads(json.dumps(AGENT_UNIT))
        self.busy: dict[str, Any] | None = None   # when set, reason answers with this busy body
        self.busy_status = 503
        self.run_busy = False                # the queued run in the list carries a busy body
        self.requests: list[httpx.Request] = []
        self.deleted: list[int] = []
        self.picker: Any = json.loads(json.dumps(PICKER))
        self.asks: list[dict[str, Any]] = []   # bodies of POST /ask to reason
        self.services = [
            _service("core", "core-1", "http://core.test"),
            _service("gateway", "gw-1", "http://gateway.test"),
            _service("fetch", "fetch-1", "http://fetch.test", schema=FETCH_SCHEMA),
            _service("fetch", "fetch-w1", None, health={"ok": True, "degraded": [], "role": "worker"}),
            _service("memory", "mem-1", "http://memory.test", status="degraded",
                     health={"ok": True, "degraded": ["embed"]}),
            _service("reason", "reason-1", "http://reason.test"),
            _service("reason", "reason-w1", None, status="degraded",
                     health={"ok": True, "degraded": ["models"], "role": "worker", "model_access": False}),
            _service("sense", "sense-1", "http://sense.test", status="down"),
        ]
        self.model_servers: dict[str, list[str]] = {}   # host label -> models it lists
        self.config = {
            "site": {"name": "my-tectum"},
            "fetch": {"per_host_rps": 2, "rss_feeds": ["https://example.org/feed.xml"],
                      "intent_model": {"endpoint": {"name": "local", "kind": "ollama",
                                                    "url": "http://models.test:11434"},
                                       "model": "small"}},
        }
        self.memory = {
            7: {"id": 7, "query": "How do heat pumps work?", "content": "They move heat.",
                "intent": "reference", "hit_count": 3, "ttl_days": 30.0, "confidence": 0.9,
                "embed_state": "ready", "embed_model": "nomic-embed-text", "source_type": "synthesis",
                "created_at": "2026-11-14T10:00:00+00:00", "expires_at": "2026-12-14T10:00:00+00:00",
                "last_used_at": "2026-11-14T11:00:00+00:00", "expired": False, "topic": "heat pumps",
                "provenance": {"fetch_request_id": 41, "fetch_document_ids": [1, 2]},
                "meta": {"reason_run_id": 3, "models": ["m1", "m2"]}},
            8: {"id": 8, "query": "<script>alert('q')</script>", "content": "<img src=x onerror=alert(1)>",
                "intent": "news", "hit_count": 0, "ttl_days": 1.0, "confidence": 0.5,
                "embed_state": "pending", "embed_model": None, "source_type": "synthesis",
                "created_at": "2026-11-13T10:00:00+00:00", "expires_at": "2026-11-14T10:00:00+00:00",
                "last_used_at": None, "expired": True, "topic": "",
                "provenance": {"fetch_request_id": None, "fetch_document_ids": []}, "meta": {}},
        }

    # ── the transport ────────────────────────────────────────────────────────

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host.split(".")[0] in self.down:
            raise httpx.ConnectError(f"{host} is down")
        self.requests.append(request)
        if host.split(".")[0] in self.model_servers:      # the model pool: plain Ollama, no token
            return self._model_server(request)
        handler = getattr(self, "_" + host.split(".")[0], None)
        if (self.garbage is not None and request.method == "GET"
                and host.split(".")[0] != "gateway" and request.url.path != "/config/pulse"):
            return httpx.Response(200, json=self.garbage)
        return handler(request) if handler else httpx.Response(404)

    def _model_server(self, r: httpx.Request) -> httpx.Response:
        if "authorization" in r.headers:
            return httpx.Response(400, json={"error": "no token goes to a model server"})
        models = self.model_servers[r.url.host.split(".")[0]]
        if r.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.0"})
        if r.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m} for m in models]})
        return httpx.Response(404)

    def add_arbiter(self, state: dict[str, Any] | None = None) -> None:
        """Register a GPU arbiter with core (there is none until this is called)."""
        self.services.append(_service("arbiter", "arbiter-1", "http://arbiter.test"))
        if state is not None:
            self.arbiter_state = state

    def _arbiter(self, r: httpx.Request) -> httpx.Response:
        if r.headers.get("authorization") != "Bearer token-for-arbiter":
            return httpx.Response(401)
        if r.url.path == "/state":
            return httpx.Response(200, json=self.arbiter_state)
        return httpx.Response(404)

    def _agent(self, r: httpx.Request) -> httpx.Response:
        """A host agent (deploy/host/): plain GET, no token."""
        if "authorization" in r.headers:
            return httpx.Response(400, json={"error": "pulse must not send a token to a host agent"})
        if r.url.path == "/status":
            return httpx.Response(200, json=self.agent_status)
        if r.url.path == "/unit":
            if r.url.params.get("name") not in ("ollama.service", "comfyui.service", "earlyoom.service"):
                return httpx.Response(404, json={"error": "not offered"})
            return httpx.Response(200, json={**self.agent_unit, "unit": r.url.params.get("name")})
        return httpx.Response(404)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def asked(self, host: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == host and r.url.path == path]

    def _core(self, r: httpx.Request) -> httpx.Response:
        path = r.url.path
        if path == "/token":
            aud = json.loads(r.content)["aud"]
            if aud != "core" and aud not in {s["name"] for s in self.services}:
                return httpx.Response(422, json={"detail": "aud is not an enabled module"})
            return httpx.Response(200, json={"token": f"token-for-{aud}", "expires_at": time.time() + 300})
        if path == "/registry/heartbeat":
            return httpx.Response(200, json={"ok": True, "config_rev": "r1"})
        if r.headers.get("authorization") != "Bearer token-for-core":
            return httpx.Response(401)
        if path == "/registry":
            return httpx.Response(200, json={"services": self.services, "persisted": True})
        if path == "/config/pulse":
            return httpx.Response(200, json={"name": "pulse", "config": {}, "present": False})
        if path == "/config":
            return httpx.Response(200, json={"sections": sorted(self.config), "rev": "r1", "stale": False})
        match = re.fullmatch(r"/config/(\w+)", path)
        if match:
            name = match.group(1)
            return httpx.Response(200, json={"name": name, "config": self.config.get(name, {}),
                                             "present": name in self.config, "unresolved": [],
                                             "rev": "r1", "stale": False})
        if path == "/call-log/summary":
            cols = r.url.params.get("group_by", "target,tool").split(",")
            rows = [("fetch", "fetch_sources", "master", 120, 3, 40, 900),
                    ("memory", "memory_recall", "reader", 60, 0, 12, 30)]
            groups = [{**{c: {"target": t, "tool": tool, "caller": caller}[c] for c in cols},
                       "calls": calls, "errors": errors, "error_rate": errors / calls,
                       "latency_ms": {"avg": p50, "max": p95 * 2, "p50": p50, "p95": p95, "p99": p95}}
                      for t, tool, caller, calls, errors, p50, p95 in rows]
            return httpx.Response(200, json={
                "since": "s", "until": "u", "group_by": cols, "truncated": False, "groups": groups,
                "total": {"calls": 180, "errors": 3, "error_rate": 3 / 180,
                          "latency_ms": {"avg": 30, "max": 1800, "p50": 25, "p95": 700, "p99": 900}}})
        if path == "/call-log":
            entries = [{"id": 2, "at": "2026-11-14T12:00:00+00:00", "caller": "master", "target": "fetch",
                        "tool": "fetch_sources", "ok": False, "latency_ms": 900,
                        "error_kind": "timeout", "bytes_in": 120, "bytes_out": 0},
                       {"id": 1, "at": "2026-11-14T11:59:00+00:00", "caller": "<b>reader</b>",
                        "target": "memory", "tool": "memory_recall", "ok": True, "latency_ms": 12,
                        "error_kind": None, "bytes_in": 80, "bytes_out": 400}]
            return httpx.Response(200, json={
                "entries": entries, "next": None if r.url.params.get("before") else "cursor-2"})
        if path == "/jobs/summary" and self.jobs_api:
            return httpx.Response(200, json={"counts": [
                {"kind": "reason.run", "capability": "gpu", "state": "queued", "count": 4},
                {"kind": "reason.run", "capability": "gpu", "state": "done", "count": 9},
                {"kind": "fetch.source", "capability": "cpu", "state": "done", "count": 30},
                {"kind": "fetch.source", "capability": "cpu", "state": "dead", "count": 1}]})
        return httpx.Response(404, json={"detail": "Not Found"})

    def _gateway(self, r: httpx.Request) -> httpx.Response:
        if r.url.path != "/status":
            return httpx.Response(404)
        key = r.headers.get("authorization", "").removeprefix("Bearer ")
        if key == MASTER_KEY:
            return httpx.Response(200, json={"version": "0.1.0"})
        if key == SCOPED_KEY:
            return httpx.Response(403, json={"detail": "this credential is limited to tool calls"})
        return httpx.Response(401, json={"detail": "unknown key"})

    def _reason(self, r: httpx.Request) -> httpx.Response:
        if r.headers.get("authorization") != "Bearer token-for-reason":
            return httpx.Response(401)
        path = r.url.path
        if self.busy is not None and path != "/drift":
            return httpx.Response(self.busy_status, json=self.busy)
        if path == "/models/picker":
            return httpx.Response(200, json=self.picker)
        if path == "/ask" and r.method == "POST":
            self.asks.append(json.loads(r.content))
            return httpx.Response(202, json={"run_id": 9, "state": "queued", "source": "quorum"})
        if path == "/runs":
            return httpx.Response(200, json={"runs": [
                {"id": 3, "question": "When did the bridge open?", "topic": "bridges", "intent": "reference",
                 "state": "done", "source": "quorum", "agreement": 0.71, "synthesis_method": "model",
                 "created_at": "2026-11-14T11:00:00+00:00", "finished_at": "2026-11-14T11:01:00+00:00",
                 "answers": 3, "contested": 2},
                {"id": 4, "question": "<script>alert('run')</script>", "topic": "", "intent": "news",
                 "state": "queued", "source": "quorum", "agreement": None, "synthesis_method": None,
                 "created_at": "2026-11-14T11:30:00+00:00", "finished_at": None, "answers": 0,
                 "contested": 0, **({"busy": BUSY} if self.run_busy else {})}], "limit": 50, "offset": 0})
        if path == "/drift":
            history = [{"run_id": run, "model": model, "topic": "bridges", "intent": "reference",
                        "drift": drift, "mean_similarity": 0.8, "solo_claims": 0, "contested_claims": 1,
                        "total_claims": 2, "answered": 3, "method": "embedding",
                        "created_at": f"2026-11-14T1{run}:00:00+00:00"}
                       for run, model, drift in ((1, "m1", 0.02), (1, "m2", 0.03), (1, "odd", 0.31),
                                                 (3, "m1", 0.04), (3, "m2", 0.02), (3, "odd", 0.44))]
            return httpx.Response(200, json={"filter": {}, "history": history, "summary": [
                {"model": "odd", "runs": 2, "mean_drift": 0.375, "max_drift": 0.44, "solo_claims": 2,
                 "contested_claims": 2, "total_claims": 4},
                {"model": "m1", "runs": 2, "mean_drift": 0.03, "max_drift": 0.04, "solo_claims": 0,
                 "contested_claims": 2, "total_claims": 4}]})
        if path == "/runs/3/divergence":
            return httpx.Response(200, json={
                "run_id": 3, "question": "When did the bridge open?", "state": "done", "source": "quorum",
                "topic": "bridges", "intent": "reference", "similarity_method": "embedding",
                "agreement": 0.71, "notes": ["m4 did not answer: no answer within 240s"],
                "plan": {"vram_budget_gb": 24.0, "skipped": [],
                         "batches": [{"parallel": ["m1", "m2"], "vram_gb": 17.5},
                                     {"parallel": ["odd", "m4"], "vram_gb": 12.0}]},
                "answers": [
                    {"model": "m1", "ok": True, "content": "The bridge opened in 1932.", "error": None,
                     "batch": 0, "duration_ms": 2100, "tokens_out": 12, "drift": 0.04},
                    {"model": "m2", "ok": True, "content": "It opened in 1932. <b>bold?</b>", "error": None,
                     "batch": 0, "duration_ms": 3300, "tokens_out": 15, "drift": 0.02},
                    {"model": "odd", "ok": True, "content": "The bridge opened in 1937.", "error": None,
                     "batch": 1, "duration_ms": 900, "tokens_out": 9, "drift": 0.44},
                    {"model": "m4", "ok": False, "content": "", "error": "no answer within 240s",
                     "batch": 1, "duration_ms": None, "tokens_out": None, "drift": None}],
                "similarities": [{"model_a": "m1", "model_b": "m2", "similarity": 0.97},
                                 {"model_a": "m1", "model_b": "odd", "similarity": 0.58},
                                 {"model_a": "m2", "model_b": "odd", "similarity": 0.55}],
                "claims": [
                    {"cluster": 0, "label": "contested", "claim": "The bridge opened in 1932.",
                     "models": ["m1", "m2"], "support": 2, "answered": 3, "contradicts": [1],
                     "wordings": [{"model": "m1", "claim": "The bridge opened in 1932."},
                                  {"model": "m2", "claim": "It opened in 1932."}]},
                    {"cluster": 1, "label": "contested", "claim": "The bridge opened in 1937.",
                     "models": ["odd"], "support": 1, "answered": 3, "contradicts": [0],
                     "wordings": [{"model": "odd", "claim": "The bridge opened in 1937."}]},
                    {"cluster": 2, "label": "consensus", "claim": "It is a steel arch bridge.",
                     "models": ["m1", "m2", "odd"], "support": 3, "answered": 3, "contradicts": [],
                     "wordings": []}],
                "claim_counts": {"contested": 2, "consensus": 1},
                "model_drift": [{"model": "odd", "drift": 0.44}, {"model": "m1", "drift": 0.04},
                                {"model": "m2", "drift": 0.02}],
                "synthesis": "Contested: 1932 [m1, m2] or 1937 [odd]. Steel arch [m1, m2, odd].",
                "synthesis_model": "m1", "synthesis_method": "model"})
        return httpx.Response(404, json={"error": "no such run"})

    def _memory(self, r: httpx.Request) -> httpx.Response:
        if r.headers.get("authorization") != "Bearer token-for-memory":
            return httpx.Response(401)
        match = re.fullmatch(r"/memory/(\d+)", r.url.path)
        if match:
            entry_id = int(match.group(1))
            if entry_id not in self.memory:
                return httpx.Response(404, json={"error": "no such memory entry"})
            if r.method == "DELETE":
                self.deleted.append(entry_id)
                del self.memory[entry_id]
                return httpx.Response(200, json={"deleted": 1})
            return httpx.Response(200, json=self.memory[entry_id])
        if r.url.path == "/memory" and r.method == "GET":
            entries = [e for e in self.memory.values()
                       if r.url.params.get("include_expired") == "true" or not e["expired"]]
            return httpx.Response(200, json={"total": len(entries), "limit": 50, "offset": 0,
                                             "entries": entries})
        return httpx.Response(404)

    def _fetch(self, r: httpx.Request) -> httpx.Response:
        if r.url.path == "/fetch/41/documents":
            return httpx.Response(200, json={"request_id": 41, "documents": [
                {"id": 1, "source_type": "wiki", "title": "Heat pump", "url": "https://wiki.test/Heat_pump",
                 "fetched_at": "2026-11-14T09:59:00+00:00", "content_sha256": "ab" * 32},
                {"id": 2, "source_type": "web", "title": "<i>How</i>", "url": "javascript:alert(1)",
                 "fetched_at": "2026-11-14T09:59:01+00:00", "content_sha256": "cd" * 32},
                {"id": 3, "source_type": "web", "title": "Not linked", "url": "https://other.test/",
                 "fetched_at": "2026-11-14T09:59:02+00:00", "content_sha256": "ef" * 32}]})
        return httpx.Response(404)
