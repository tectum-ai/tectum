import pytest
from fastapi.testclient import TestClient

from tectum_core.app import create_core_app
from tectum_core.config_store import ConfigStore

ROOT = "unit-test-root-key"
ADMIN = {"Authorization": f"Bearer {ROOT}"}

SECRETS = {
    "gateway": "gateway-module-secret-0123456789abcd",
    "fetch": "fetch-module-secret-0123456789abcdef",
    "memory": "memory-module-secret-0123456789abcde",
    "pulse": "pulse-module-secret-0123456789abcdef",
}

EXAMPLE_YAML = """\
site: {name: test-site}
core: {token_ttl_s: 120, token_max_ttl_s: 600}
models:
  endpoints:
    - {name: local, kind: ollama, url: "http://models.test:11434"}
    - {name: big, kind: openai, url: "http://big.test/v1"}
  embed: {endpoint: local, model: nomic-embed-text}
fetch:
  workers: 2
  sources: {rss: true, web: false}
memory:
  embed: {endpoint: local, model: nomic-embed-text}
reason:
  endpoints: [local, big, ghost]
  stages: [{name: draft, endpoint: big}, {name: check, endpoint: nowhere}]
"""


class FakeDatabase:
    """In-memory stand-in for Postgres that can be switched off."""

    def __init__(self):
        self.down = False
        self.job_counts = []
        self.rows = {}
        self.migrated = set()
        self.migrate_calls = 0
        self.provisioned = []
        self.prune_calls = []
        self.prune_results = []
        self.calls = []
        self.event_ids = set()
        self.closed = 0

    def _check(self):
        if self.down:
            raise ConnectionError("database is down")

    async def ensure_connected(self):
        self._check()

    async def migrate(self):
        self._check()
        self.migrate_calls += 1
        new = [f for f in ["001_core.sql"] if f not in self.migrated]
        self.migrated.update(new)
        return new

    async def provision(self, modules):
        self._check()
        self.provisioned.append(sorted(modules))

    async def load_services(self):
        self._check()
        return list(self.rows.values())

    async def save_services(self, records):
        self._check()
        for r in records:
            self.rows[r.key] = r

    async def delete_services(self, keys):
        self._check()
        for key in keys:
            self.rows.pop(key, None)

    async def reset(self):
        self.closed += 1

    async def close(self):
        self.closed += 1

    async def summarize_jobs(self):
        self._lane()
        return list(self.job_counts)

    # pruning
    async def prune_jobs(self, older_than_days, limit):
        self._check()
        self.prune_calls.append(("jobs", older_than_days, limit))
        return self.prune_results.pop(0) if self.prune_results else 0

    async def prune_call_log(self, older_than_days, limit):
        self._check()
        self.prune_calls.append(("call_log", older_than_days, limit))
        return 0

    # call log: same contract as PostgresDatabase, in memory
    def _lane(self):
        from tectum_core.db import DatabaseUnavailable

        if self.down:
            raise DatabaseUnavailable("ConnectionError")

    async def insert_calls(self, rows):
        self._lane()
        new = 0
        for row in rows:
            if row.event_id is not None and row.event_id in self.event_ids:
                continue
            if row.event_id is not None:
                self.event_ids.add(row.event_id)
            self.calls.append((len(self.calls) + 1, row))
            new += 1
        return new

    def _matching(self, flt):
        out = []
        for row_id, r in self.calls:
            if flt.since is not None and r.at < flt.since:
                continue
            if flt.until is not None and r.at >= flt.until:
                continue
            if any(getattr(flt, c) is not None and getattr(r, c) != getattr(flt, c)
                   for c in ("target", "tool", "caller", "ok")):
                continue
            out.append((row_id, r))
        return out

    async def query_calls(self, flt, limit, before):
        from tectum_core.calllog import entry_dict

        self._lane()
        rows = sorted(self._matching(flt), key=lambda x: (x[1].at, x[0]), reverse=True)
        if before is not None:
            # whole microseconds, as Postgres stores them: comparing rounded floats is off
            # by one ulp for some timestamps and returned a page's last row twice
            def micros(t):
                return int(round(t * 1_000_000))
            rows = [x for x in rows if (micros(x[1].at), x[0]) < (micros(before[0]), before[1])]
        return [entry_dict(i, r) for i, r in rows[:limit]]

    async def summarize_calls(self, flt, group_by):
        self._lane()

        def shape(rows):
            lat = sorted(r.latency_ms for _, r in rows)
            errors = sum(1 for _, r in rows if not r.ok)
            return {"calls": len(rows), "errors": errors,
                    "error_rate": round(errors / len(rows), 4) if rows else 0.0,
                    "latency_ms": {"max": lat[-1] if lat else None}}

        rows = self._matching(flt)
        groups = {}
        for item in rows:
            groups.setdefault(tuple(getattr(item[1], c) for c in group_by), []).append(item)
        ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        return {"total": shape(rows), "truncated": False,
                "groups": [{**dict(zip(group_by, k)), **shape(v)} for k, v in ordered]}


@pytest.fixture
def db():
    return FakeDatabase()


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "tectum.yaml"
    path.write_text(EXAMPLE_YAML)
    return path


@pytest.fixture
def make_core(db, config_path):
    def _make(**kw):
        kw.setdefault("db", db)
        kw.setdefault("config", ConfigStore(config_path))
        kw.setdefault("module_secrets", SECRETS)
        return create_core_app(
            root_key=ROOT, instance="core-test", run_keeper=False, configure_logging=False, **kw
        )

    return _make


@pytest.fixture
def app(make_core):
    return make_core()


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def issue(client, sub="fetch", aud="core", **body):
    """A token for `sub`, obtained the way a module does: with its own secret."""
    resp = client.post(
        "/token", json={"aud": aud, **body}, headers={"Authorization": f"Bearer {SECRETS[sub]}"}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def bearer(client, sub="fetch", aud="core", **body):
    return {"Authorization": f"Bearer {issue(client, sub, aud, **body)['token']}"}


def manifest(name="fetch", port=4730, **extra):
    return {"name": name, "version": "0.1.0", "port": port, "capabilities": ["cpu"], **extra}
