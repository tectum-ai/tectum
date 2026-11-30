import os
import time

import pytest

from tectum_common import MissingSetting, tokens
from tectum_common.settings import BadSetting
from tectum_core.secrets import identify, load_module_secrets
from tectum_core.app import build_from_env
from tectum_core.config_store import ConfigStore

from .conftest import ADMIN, ROOT, SECRETS, bearer, issue, manifest



# -- contract endpoints ----------------------------------------------------------


def test_core_serves_contract_endpoints_without_auth(client):
    health = client.get("/health").json()
    assert health["ok"] is True and health["version"] == "0.1.0"
    m = client.get("/manifest").json()
    assert m["name"] == "core" and m["port"] == 4700 and m["schema"] == "core"
    assert m["config_schema"]["properties"]["token_ttl_s"]["default"] == 300
    assert "tectum_requests_total" in client.get("/metrics").text


@pytest.mark.parametrize(
    "method,path",
    [("post", "/token/verify"), ("post", "/registry/heartbeat"),
     ("get", "/registry"), ("get", "/registry/fetch"), ("get", "/config"), ("get", "/config/fetch")],
)
def test_everything_else_requires_auth(client, method, path):
    resp = getattr(client, method)(path)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith("Bearer")


# -- tokens ----------------------------------------------------------------------


def secret_header(name):
    return {"Authorization": f"Bearer {SECRETS[name]}"}


def test_token_needs_a_known_secret(client):
    assert client.post("/token", json={"aud": "core"}).status_code == 401
    wrong = {"Authorization": "Bearer " + "x" * 36}
    resp = client.post("/token", json={"aud": "core"}, headers=wrong)
    assert resp.status_code == 401 and resp.headers["www-authenticate"].startswith("Bearer")
    # A token is not a credential for getting more tokens.
    assert client.post("/token", json={"aud": "core"}, headers=bearer(client)).status_code == 401


def test_module_gets_a_token_for_its_own_identity_only(client):
    body = issue(client, "fetch", aud="memory")
    claims = tokens.verify(tokens.derive_signing_key(SECRETS["memory"]), body["token"], "memory")
    assert claims["sub"] == "fetch" and claims["aud"] == "memory" and claims["iss"] == "tectum-core"
    assert body["expires_at"] == claims["exp"] and body["token_type"] == "Bearer"
    # naming itself is allowed, naming anyone else is not
    ok = client.post("/token", json={"aud": "memory", "sub": "fetch"}, headers=secret_header("fetch"))
    assert ok.status_code == 200
    for other in ("memory", "pulse", "core", "admin"):
        resp = client.post(
            "/token", json={"aud": "memory", "sub": other}, headers=secret_header("fetch")
        )
        assert resp.status_code == 403, other


def test_token_is_verifiable_only_by_its_audience(client):
    token = issue(client, "fetch", aud="memory")["token"]
    for holder in ("fetch", "pulse"):
        with pytest.raises(tokens.TokenError):
            tokens.verify(tokens.derive_signing_key(SECRETS[holder]), token, "memory")
    with pytest.raises(tokens.TokenError):
        tokens.verify(tokens.derive_signing_key(ROOT), token, "memory")
    # and core refuses a token addressed to a module
    assert client.get("/registry", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_tokens_for_core_are_signed_from_the_root_key(client):
    token = issue(client, "fetch", aud="core")["token"]
    assert tokens.verify(tokens.derive_signing_key(ROOT), token, "core")["sub"] == "fetch"
    assert client.get("/registry", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_audience_must_be_core_or_an_enabled_module(client):
    for aud in ("reason", "*", "nobody"):
        resp = client.post("/token", json={"aud": aud}, headers=secret_header("fetch"))
        assert resp.status_code == 422, aud
    assert client.post("/token", json={}, headers=secret_header("fetch")).status_code == 422


def test_admin_can_issue_for_any_subject_but_must_name_it(client):
    resp = client.post("/token", json={"aud": "memory", "sub": "pulse"}, headers=ADMIN)
    assert resp.status_code == 200
    claims = tokens.verify(tokens.derive_signing_key(SECRETS["memory"]), resp.json()["token"], "memory")
    assert claims["sub"] == "pulse"
    assert client.post("/token", json={"aud": "memory"}, headers=ADMIN).status_code == 422


def test_token_ttl_defaults_and_cap_come_from_tectum_yaml(client):
    assert issue(client)["ttl_s"] == 120
    assert issue(client, ttl_s=30)["ttl_s"] == 30
    assert issue(client, ttl_s=999999)["ttl_s"] == 600
    exp = issue(client, ttl_s=30)["expires_at"]
    assert 25 <= exp - time.time() <= 31
    assert client.post(
        "/token", json={"aud": "core", "ttl_s": 0}, headers=secret_header("fetch")
    ).status_code == 422


def test_verify_endpoint(client):
    token = issue(client, "fetch", aud="memory")["token"]
    headers = bearer(client)
    ok = client.post("/token/verify", json={"token": token, "aud": "memory"}, headers=headers).json()
    assert ok["valid"] is True and ok["claims"]["sub"] == "fetch"
    bad = client.post("/token/verify", json={"token": token, "aud": "pulse"}, headers=headers).json()
    assert bad["valid"] is False


# -- registry --------------------------------------------------------------------


def beat(client, name="fetch", headers=None, **body):
    payload = {"manifest": manifest(name), "health": {"ok": True, "degraded": []}, **body}
    return client.post(
        "/registry/heartbeat", json=payload, headers=headers or bearer(client, name)
    )


def test_registry_shows_declared_endpoints(client):
    syslog = {"name": "syslog", "protocol": "udp", "port": 5140}
    body = {"manifest": manifest("gateway", 4710, endpoints=[syslog]), "health": {"ok": True, "degraded": []}}
    headers = bearer(client, "gateway")
    assert client.post("/registry/heartbeat", json=body, headers=headers).status_code == 200
    shown = client.get("/registry/gateway", headers=bearer(client, "pulse")).json()["services"][0]
    assert shown["endpoints"] == [syslog] and shown["manifest"]["endpoints"] == [syslog]
    bad = {**body, "manifest": manifest("gateway", 4710, endpoints=["udp/5140"])}
    assert client.post("/registry/heartbeat", json=bad, headers=headers).status_code in (400, 422)
    beat(client, "fetch")
    assert client.get("/registry/fetch", headers=bearer(client, "pulse")).json()["services"][0]["endpoints"] == []


def test_heartbeat_then_listing(client):
    resp = beat(client, instance="fetch-1", url="http://fetch:4730")
    assert resp.json()["config_rev"]
    assert resp.status_code == 200
    assert resp.json()["status"] == "up" and resp.json()["heartbeat_interval_s"] == 30
    beat(client, instance="fetch-2")
    beat(client, "memory")

    listing = client.get("/registry", headers=bearer(client, "pulse")).json()["services"]
    assert [(s["name"], s["instance"]) for s in listing] == [
        ("fetch", "fetch-1"), ("fetch", "fetch-2"), ("memory", "memory"),
    ]
    first = listing[0]
    assert first["url"] == "http://fetch:4730" and first["status"] == "up"
    assert first["manifest"]["port"] == 4730 and first["capabilities"] == ["cpu"]
    assert listing[1]["url"] is None  # a worker with no port
    assert listing[2]["url"] is None

    only = client.get("/registry/fetch", headers=ADMIN).json()["services"]
    assert len(only) == 2
    assert client.get("/registry/nope", headers=ADMIN).status_code == 404


def test_heartbeat_health_drives_status(client):
    beat(client, health={"ok": True, "degraded": ["db"]})
    beat(client, "memory", health={"ok": False, "degraded": []})
    status = {s["name"]: s["status"] for s in client.get("/registry", headers=ADMIN).json()["services"]}
    assert status == {"fetch": "degraded", "memory": "unhealthy"}


def test_module_cannot_register_as_another_module(client):
    assert beat(client, "memory", headers=bearer(client, "fetch")).status_code == 403
    assert beat(client, "memory", headers=ADMIN).status_code == 200


def test_bad_manifest_is_rejected(client):
    for bad in ({"name": "fetch"}, {"name": "fetch", "version": "1", "port": "x"},
                {"name": "fetch", "version": "1", "port": 1, "capabilities": ["quantum"]}):
        resp = client.post("/registry/heartbeat", json={"manifest": bad}, headers=ADMIN)
        assert resp.status_code == 422


# -- config ----------------------------------------------------------------------


def test_config_section_is_served(client):
    headers = bearer(client)
    body = client.get("/config/fetch", headers=headers).json()
    assert body["config"] == {"workers": 2, "sources": {"rss": True, "web": False}}
    assert body["present"] is True and body["stale"] is False
    absent = client.get("/config/gateway", headers=headers).json()
    assert absent["config"] == {} and absent["present"] is False
    assert client.get("/config", headers=headers).json()["sections"] == [
        "core", "fetch", "memory", "models", "reason", "site",
    ]


def test_resolved_endpoints_carry_the_shared_host_rules():
    from tectum_core.resolve import endpoints_by_name, resolve_endpoints

    models = {"max_model_gb": 12, "keep_alive": "90s", "vram_budget_gb": 20,
              "endpoints": [{"name": "local", "kind": "ollama", "url": "http://m.test"},
                            {"name": "own", "kind": "ollama", "url": "http://o.test", "keep_alive": "10s"}]}
    section, unresolved = resolve_endpoints(
        {"embed": {"endpoint": "local", "model": "e"}, "other": {"endpoint": "own"}}, endpoints_by_name(models))
    assert unresolved == []
    # the cap and keep_alive travel with the endpoint; an endpoint's own value wins; nothing else leaks
    assert section["embed"]["endpoint"] == {"name": "local", "kind": "ollama", "url": "http://m.test",
                                            "max_model_gb": 12, "keep_alive": "90s"}
    assert section["other"]["endpoint"]["keep_alive"] == "10s"
    assert "vram_budget_gb" not in section["embed"]["endpoint"]
    # the cap is per client: a module with a profile is served its own, others the default
    models["clients"] = {"memory": {"max_model_gb": 2}, "bulk": {"allow_large": True}}
    assert endpoints_by_name(models, client="memory")["local"]["max_model_gb"] == 2
    assert endpoints_by_name(models, client="fetch")["local"]["max_model_gb"] == 12
    bulk = endpoints_by_name(models, client="bulk")["local"]
    assert bulk["allow_large"] is True and bulk["max_model_gb"] == 12
    assert "allow_large" not in endpoints_by_name(models, client="fetch")["local"]
    # a models section that states neither adds nothing: modules fall back to the defaults
    plain = endpoints_by_name({"endpoints": [{"name": "local", "url": "http://m.test"}]})
    assert plain["local"] == {"name": "local", "url": "http://m.test"}


def test_named_model_endpoints_are_resolved_when_serving_a_section(client):
    headers = bearer(client, "memory")
    local = {"name": "local", "kind": "ollama", "url": "http://models.test:11434"}
    big = {"name": "big", "kind": "openai", "url": "http://big.test/v1"}

    memory = client.get("/config/memory", headers=headers).json()
    assert memory["config"] == {"embed": {"endpoint": local, "model": "nomic-embed-text"}}
    assert memory["unresolved"] == []

    reason = client.get("/config/reason", headers=headers).json()
    assert reason["config"]["endpoints"] == [local, big, "ghost"]
    assert reason["config"]["stages"] == [
        {"name": "draft", "endpoint": big}, {"name": "check", "endpoint": "nowhere"},
    ]
    assert reason["unresolved"] == ["ghost", "nowhere"]

    models = client.get("/config/models", headers=headers).json()["config"]
    assert models["embed"]["endpoint"] == local and models["endpoints"] == [local, big]
    assert client.get("/config/fetch", headers=headers).json()["unresolved"] == []


def test_config_is_reread_when_the_file_changes(client, config_path):
    headers = bearer(client)
    rev1 = client.get("/config/fetch", headers=headers).json()["rev"]
    config_path.write_text("fetch: {workers: 6}\n")
    os.utime(config_path, ns=(1, 1))  # force a new mtime regardless of clock resolution
    body = client.get("/config/fetch", headers=headers).json()
    assert body["config"] == {"workers": 6} and body["rev"] != rev1


def test_config_file_replaced_by_an_editor_is_seen(client, config_path):
    """vim and `sed -i` write a new file and rename it over the old one (new inode).
    Core reads by path inside a mounted directory, so the replacement is what it sees."""
    headers = bearer(client)
    before = client.get("/config/fetch", headers=headers).json()
    inode = config_path.stat().st_ino
    replacement = config_path.with_name("tectum.yaml.tmp")
    replacement.write_text(config_path.read_text().replace("workers: 2", "workers: 9"))
    os.replace(replacement, config_path)
    assert config_path.stat().st_ino != inode
    after = client.get("/config/fetch", headers=headers).json()
    assert after["config"]["workers"] == 9 and after["rev"] != before["rev"]
    # and a file that goes missing for a moment (delete, then recreate) recovers
    text = config_path.read_text()
    config_path.unlink()
    assert client.get("/config/fetch", headers=headers).json()["stale"] is True
    config_path.write_text(text.replace("workers: 9", "workers: 4"))
    again = client.get("/config/fetch", headers=headers).json()
    assert again["config"]["workers"] == 4 and again["stale"] is False


def test_broken_config_keeps_last_good_copy_and_degrades(client, config_path):
    headers = bearer(client)
    client.get("/config/fetch", headers=headers)
    config_path.write_text("fetch: [unclosed\n")
    os.utime(config_path, ns=(2, 2))
    body = client.get("/config/fetch", headers=headers).json()
    assert body["config"]["workers"] == 2 and body["stale"] is True
    health = client.get("/health").json()
    assert health["ok"] is True and "config" in health["degraded"]
    assert health["detail"]["config"] == "invalid_yaml"
    assert "last good copy" in health["detail"]["config_fix"]


@pytest.mark.parametrize("kind", ["missing", "directory", "not_mapping"])
def test_core_runs_without_a_usable_config_file(make_core, tmp_path, kind):
    from fastapi.testclient import TestClient

    path = tmp_path / "nope.yaml"
    if kind == "directory":
        path.mkdir()
    elif kind == "not_mapping":
        path.write_text("- just\n- a list\n")
    with TestClient(make_core(config=ConfigStore(path))) as client:
        health = client.get("/health")
        assert health.status_code == 200 and "config" in health.json()["degraded"]
        assert client.get("/config/fetch", headers=ADMIN).status_code == 503
        # Tokens and the registry do not depend on the file.
        assert issue(client)["ttl_s"] == 300
        assert beat(client).status_code == 200


# -- boot ------------------------------------------------------------------------

GOOD_ENV = {"TECTUM_ROOT_KEY": "root-key-k1" * 6, "TECTUM_DB_PASSWORD": "db-pass-p2" * 6}


@pytest.mark.parametrize("missing", ["TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD"])
def test_boot_fails_naming_the_missing_variable(missing):
    with pytest.raises(MissingSetting, match=missing):
        build_from_env({**GOOD_ENV, missing: ""})


def test_module_secrets_come_from_the_environment():
    env = {
        **GOOD_ENV,
        "TECTUM_SECRET_FETCH": "fetch-sec-f3" * 5,
        "TECTUM_SECRET_MEMORY": "memory-sec-m4" * 5,
        "TECTUM_SECRET_PULSE": "",          # declared, not enabled
        "TECTUM_SECRETS_UNRELATED": "zzz",
    }
    assert load_module_secrets(env, env["TECTUM_ROOT_KEY"]) == {"fetch": "fetch-sec-f3" * 5, "memory": "memory-sec-m4" * 5}
    assert identify({"fetch": "fetch-sec-f3" * 5, "memory": "memory-sec-m4" * 5}, "memory-sec-m4" * 5) == "memory"
    assert identify({"fetch": "fetch-sec-f3" * 5}, "nope") is None
    assert identify({}, "") is None


@pytest.mark.parametrize(
    "extra,needle",
    [
        ({"TECTUM_SECRET_FETCH": "tiny-value"}, "TECTUM_SECRET_FETCH"),
        ({"TECTUM_SECRET_CORE": "core-sec-c6" * 6}, "TECTUM_SECRET_CORE"),
        ({"TECTUM_SECRET_FETCH": "root-key-k1" * 6}, "TECTUM_ROOT_KEY"),
        ({"TECTUM_SECRET_FETCH": "shared-sec-s5" * 5, "TECTUM_SECRET_MEMORY": "shared-sec-s5" * 5}, "TECTUM_SECRET_"),
        ({"TECTUM_SECRET_9BAD": "shared-sec-s5" * 5}, "TECTUM_SECRET_9BAD"),
    ],
)
def test_unusable_module_secret_fails_at_boot_without_echoing_it(extra, needle):
    with pytest.raises(BadSetting) as err:
        build_from_env({**GOOD_ENV, **extra})
    message = str(err.value)
    assert needle in message
    assert not any(v in message for v in extra.values())


def test_main_exits_nonzero_without_printing_values(monkeypatch, capsys):
    from tectum_core import __main__ as entry

    monkeypatch.setenv("TECTUM_ROOT_KEY", "super-secret-value-123")
    monkeypatch.delenv("TECTUM_DB_PASSWORD", raising=False)
    assert entry.main() == 78
    err = capsys.readouterr().err
    assert "TECTUM_DB_PASSWORD" in err and "super-secret-value-123" not in err


def test_core_has_no_mcp_endpoint(client):
    assert client.post("/mcp", json={}, headers=ADMIN).status_code == 404
    assert client.get("/manifest").json()["tools"] == []


def test_jobs_summary_counts_by_kind_capability_and_state(client, db):
    assert client.get("/jobs/summary").status_code == 401
    assert client.get("/jobs/summary", headers=bearer(client, "pulse")).json() == {"counts": []}
    db.job_counts = [
        {"kind": "fetch.request", "capability": "cpu", "state": "done", "count": 7},
        {"kind": "reason.run", "capability": "gpu", "state": "queued", "count": 2},
    ]
    body = client.get("/jobs/summary", headers=bearer(client, "pulse")).json()
    assert body == {"counts": db.job_counts}
    db.down = True
    assert client.get("/jobs/summary", headers=bearer(client, "pulse")).status_code == 503


def test_registry_rev_changes_with_what_a_reader_acts_on_and_long_poll_returns_on_change(client):
    import threading
    import time

    reader = bearer(client, "pulse")
    empty = client.get("/registry", headers=reader).json()["rev"]
    beat(client, instance="fetch-1", url="http://fetch:4730")
    one = client.get("/registry", headers=reader).json()["rev"]
    assert one != empty
    beat(client, instance="fetch-1", url="http://fetch:4730")           # the same again: same rev
    assert client.get("/registry", headers=reader).json()["rev"] == one

    # nothing changes: the reply is held for wait_s, and says so with the same rev
    started = time.monotonic()
    held = client.get("/registry", params={"after": one, "wait_s": 0.6}, headers=reader).json()
    assert held["rev"] == one and 0.5 <= time.monotonic() - started < 3

    # a module turns up while a reader waits: the reader hears at once, not after wait_s
    memory_headers = bearer(client, "memory")
    timer = threading.Timer(0.3, lambda: beat(client, "memory", headers=memory_headers))
    timer.start()
    started = time.monotonic()
    woken = client.get("/registry", params={"after": one, "wait_s": 20}, headers=reader).json()
    timer.join()
    assert woken["rev"] != one and time.monotonic() - started < 5
    assert {s["name"] for s in woken["services"]} >= {"fetch", "memory"}
    # a stale rev returns immediately; too long a wait is refused
    assert client.get("/registry", params={"after": "old", "wait_s": 20}, headers=reader).status_code == 200
    assert client.get("/registry", params={"after": one, "wait_s": 500}, headers=reader).status_code == 422


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file, so permissions cannot be shown")
def test_a_config_core_may_not_read_is_reported_loudly_with_the_fix_and_recovers(make_core, tmp_path, caplog):
    """What a config directory of mode 0700 looks like to core's container user."""
    import logging

    from fastapi.testclient import TestClient

    from tectum_core import config_store

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    path = config_dir / "tectum.yaml"
    path.write_text("fetch: {workers: 3}\n")
    config_dir.chmod(0o000)              # core's user may not enter it
    now = [0.0]
    store = ConfigStore(path, clock=lambda: now[0])
    try:
        with caplog.at_level(logging.ERROR, logger="tectum.core.config"):
            with TestClient(make_core(config=store)) as client:
                health = client.get("/health").json()
                assert health["ok"] is True and "config" in health["degraded"]
                assert health["detail"]["config"] == "permission_denied"
                fix = health["detail"]["config_fix"]
                assert "uid 10001" in fix and "0755" in fix and "0644" in fix and "./tectum init" in fix
                refused = client.get("/config/fetch", headers=ADMIN)
                assert refused.status_code == 503 and "permission_denied" in refused.json()["detail"]
                errors = [r for r in caplog.records if r.levelno == logging.ERROR]
                assert len(errors) == 1 and errors[0].getMessage() == "config file not usable"
                assert errors[0].serving == "nothing: modules run on their defaults"
                # asked again and again: not a log line per request, but a reminder every few minutes
                for _ in range(5):
                    client.get("/health")
                assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
                now[0] += config_store.REMIND_S + 1
                client.get("/health")
                assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 2

                config_dir.chmod(0o755)          # what ./tectum init now does
                assert client.get("/config/fetch", headers=ADMIN).json()["config"] == {"workers": 3}
                health = client.get("/health").json()
                assert "config" not in health["degraded"] and "config_fix" not in health["detail"]
    finally:
        config_dir.chmod(0o755)


def test_the_arbiters_endpoint_is_marked_in_the_pool_and_nowhere_else():
    from tectum_core.resolve import endpoints_by_name, mark_arbiter

    models = {"endpoints": [{"name": "local", "url": "http://m.test"},
                            {"name": "spare", "url": "http://s.test", "priority": 10},
                            {"name": "remote", "url": "http://r.test", "arbiter": False}]}
    marked = mark_arbiter(models, {"endpoint": "local"})
    assert [e.get("arbiter") for e in marked["endpoints"]] == [True, None, False]
    assert "arbiter" not in models["endpoints"][0]                 # the file's copy is untouched
    assert endpoints_by_name(marked)["local"]["arbiter"] is True
    # an explicit false is kept, a name no endpoint has changes nothing, no arbiter section is fine
    assert mark_arbiter(models, {"endpoint": "remote"})["endpoints"][2]["arbiter"] is False
    assert mark_arbiter(models, {"endpoint": "ghost"})["endpoints"] == models["endpoints"]
    assert mark_arbiter(models, {}) is models and mark_arbiter(models, None) is models


def test_core_serves_the_models_section_with_the_arbiters_endpoint_marked(client, config_path):
    headers = bearer(client, "memory")
    text = config_path.read_text()
    config_path.write_text(text + "arbiter:\n  endpoint: local\n")
    os.utime(config_path, ns=(1, 1))
    models = client.get("/config/models", headers=headers).json()["config"]
    assert [e.get("arbiter") for e in models["endpoints"]] == [True, None]
    memory = client.get("/config/memory", headers=headers).json()["config"]
    assert memory["embed"]["endpoint"]["arbiter"] is True
