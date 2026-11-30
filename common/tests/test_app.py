"""A module built with create_module_app meets the contract, with core unreachable."""

import httpx
import pytest
from fastapi.testclient import TestClient

from tectum_common import Manifest, MissingSetting, create_module_app, tokens

SECRET = "demo-module-secret-for-unit-tests"
MANIFEST = Manifest(
    name="demo", version="1.2.3", port=4799, needs=("db",), schema="tectum_demo"
)


def dead_core() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("core is down", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def make_app(**kw):
    kw.setdefault("http_client", dead_core())
    app = create_module_app(MANIFEST, secret=SECRET, configure_logging=False, environ={}, **kw)
    api = app.state.tectum.router()

    @api.get("/things/{thing_id}")
    async def thing(thing_id: str):
        return {"id": thing_id}

    app.include_router(api)
    return app


def bearer(aud="demo", secret=SECRET, **kw):
    token, _ = tokens.issue(tokens.derive_signing_key(secret), "caller", aud, **kw)
    return {"Authorization": f"Bearer {token}"}


def test_open_endpoints_need_no_auth_and_work_with_core_down():
    with TestClient(make_app()) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"ok": True, "degraded": ["core"], "version": "1.2.3"}
        manifest = client.get("/manifest").json()
        assert manifest["name"] == "demo" and manifest["port"] == 4799
        assert manifest["capabilities"] == ["cpu"] and manifest["schema"] == "tectum_demo"
        assert set(manifest) == {
            "name", "version", "port", "capabilities", "needs", "tools", "config_schema", "schema",
            "endpoints",
        }
        assert client.get("/metrics").status_code == 200


def test_protected_route_requires_bearer():
    with TestClient(make_app()) as client:
        resp = client.get("/things/1")
        assert resp.status_code == 401
        assert resp.headers["www-authenticate"].startswith("Bearer")
        assert client.get("/things/1", headers={"Authorization": "Basic abc"}).status_code == 401
        assert client.get("/things/1", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.get("/things/1", headers=bearer()).json() == {"id": "1"}


def test_token_checks_audience_expiry_and_key():
    with TestClient(make_app()) as client:
        assert client.get("/things/1", headers=bearer(aud="other")).status_code == 401
        assert client.get("/things/1", headers=bearer(aud="*")).status_code == 401
        assert client.get("/things/1", headers=bearer(ttl_s=1, now=1000)).status_code == 401
        # A token minted with any other secret (another module's, or the root key) is refused.
        assert client.get("/things/1", headers=bearer(secret="other-secret")).status_code == 401
        # The module secret itself is not a credential on the module's own routes.
        raw = {"Authorization": f"Bearer {SECRET}"}
        assert client.get("/things/1", headers=raw).status_code == 401


def test_metrics_are_labelled_by_route_template():
    with TestClient(make_app()) as client:
        client.get("/things/1", headers=bearer())
        client.get("/things/2", headers=bearer())
        client.get("/things/3")
        client.get("/no-such-route")
        text = client.get("/metrics").text
    assert 'tectum_requests_total{module="demo",route="/things/{thing_id}",status="200"} 2.0' in text
    assert 'tectum_requests_total{module="demo",route="/things/{thing_id}",status="401"} 1.0' in text
    assert 'route="unmatched",status="404"' in text
    assert "tectum_request_seconds_bucket{" in text
    assert "/things/1" not in text


def test_health_is_200_when_degraded_and_503_only_when_not_ok():
    app = make_app(health=lambda: {"ok": True, "degraded": ["db"]})
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True and resp.json()["degraded"] == ["core", "db"]

    async def broken():
        return {"ok": False, "degraded": ["db"]}

    with TestClient(make_app(health=broken)) as client:
        resp = client.get("/health")
        assert resp.status_code == 503 and resp.json()["ok"] is False

    def raises():
        raise RuntimeError("boom")

    with TestClient(make_app(health=raises)) as client:
        resp = client.get("/health")
        assert resp.status_code == 503
        assert "health_check_error" in resp.json()["degraded"]


def test_missing_module_secret_fails_at_boot_naming_the_variable():
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        create_module_app(MANIFEST, environ={}, configure_logging=False)
    # The root key is not a substitute: modules do not hold it.
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        create_module_app(MANIFEST, environ={"TECTUM_ROOT_KEY": "app-root-x9" * 6}, configure_logging=False)


def test_manifest_validation():
    from tectum_common.manifest import ManifestError, db_name_for, secret_env_name

    for bad in (
        {"name": "Bad Name", "version": "1", "port": 1},
        {"name": "has-hyphen", "version": "1", "port": 1},
        {"name": "ok", "version": "1", "port": 0},
        {"name": "ok", "version": "1", "port": 1, "capabilities": ["tpu"]},
        {"name": "ok", "version": "1", "port": 1, "tools": "one"},
        {"name": "ok", "port": 1},
        {"name": "ok", "version": "1", "port": 1, "endpoints": "udp/514"},
        {"name": "ok", "version": "1", "port": 1, "endpoints": ["udp/514"]},
        {"name": "ok", "version": "1", "port": 1, "endpoints": {"name": "syslog"}},
        {"name": "ok", "version": "1", "port": 1, "endpoints": [{}] * 33},
        "nope",
    ):
        with pytest.raises(ManifestError):
            Manifest.from_dict(bad)
    assert Manifest.from_dict(MANIFEST.to_dict()) == MANIFEST
    assert Manifest.from_dict({"name": "worker", "version": "1"}).port is None
    # endpoints: optional, free-form objects, carried through unchanged
    assert MANIFEST.to_dict()["endpoints"] == []
    syslog = {"name": "syslog", "protocol": "udp", "port": 5140, "anything": {"goes": True}}
    with_port = Manifest.from_dict({"name": "sense", "version": "1", "port": 4750, "endpoints": [syslog]})
    assert with_port.to_dict()["endpoints"] == [syslog]
    assert Manifest.from_dict(with_port.to_dict()) == with_port
    assert db_name_for("fetch") == "tectum_fetch"
    assert secret_env_name("fetch") == "TECTUM_SECRET_FETCH"
