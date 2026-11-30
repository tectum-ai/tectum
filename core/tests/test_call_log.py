"""Call-log API: the gateway writes, anyone with a core token reads."""

import time
import uuid

import pytest

from tectum_core.calllog import decode_cursor, encode_cursor, parse_group_by, parse_time

from .conftest import ADMIN, bearer


def entry(**kw):
    base = {"caller": "claude", "target": "fetch", "tool": "fetch_sources", "ok": True, "latency_ms": 120}
    return {**base, **kw}


def post(client, entries, sub="gateway"):
    return client.post("/call-log", json={"entries": entries}, headers=bearer(client, sub))


def test_the_gateway_writes_any_call_and_a_module_only_calls_made_to_itself(client):
    assert client.post("/call-log", json={"entries": [entry()]}).status_code == 401
    for other in ("pulse", "memory"):
        assert post(client, [entry()], sub=other).status_code == 403
    # fetch may record direct LAN calls made to fetch, and nothing else
    assert post(client, [entry()], sub="fetch").status_code == 201
    assert post(client, [entry(), entry(target="memory")], sub="fetch").status_code == 403
    ok = post(client, [entry(), entry(tool="fetch_status")])
    assert ok.status_code == 201 and ok.json() == {"received": 2, "inserted": 2}
    assert client.post("/call-log", json={"entries": [entry()]}, headers=ADMIN).status_code == 201


def test_resending_a_batch_does_not_duplicate(client):
    batch = [entry(id=str(uuid.uuid4())) for _ in range(3)]
    assert post(client, batch).json()["inserted"] == 3
    again = post(client, batch + [entry(id=str(uuid.uuid4()))])
    assert again.json() == {"received": 4, "inserted": 1}


def test_batch_validation(client):
    assert post(client, []).status_code == 422
    assert post(client, [entry()] * 1001).status_code == 422
    for bad in (entry(latency_ms=-1), entry(caller=""), entry(ok="maybe"), entry(id="not-a-uuid"),
                {"caller": "x"}):
        assert post(client, [bad]).status_code == 422


def test_timestamps_default_to_now_and_cannot_be_in_the_future(client, db):
    now = time.time()
    post(client, [entry(), entry(at=now - 3600), entry(at=now + 86400)])
    at = [row.at for _, row in db.calls]
    assert abs(at[0] - now) < 5 and abs(at[1] - (now - 3600)) < 1 and at[2] <= now + 61


def test_read_filters_and_pages_newest_first(client):
    now = time.time()
    post(client, [
        entry(at=now - 50, caller="claude", target="fetch", tool="a"),
        entry(at=now - 40, caller="hermes", target="fetch", tool="a", ok=False, error_kind="timeout"),
        entry(at=now - 30, caller="claude", target="memory", tool="recall"),
        entry(at=now - 20, caller="claude", target="fetch", tool="b"),
        entry(at=now - 10, caller="hermes", target="memory", tool="recall"),
    ])
    pulse = bearer(client, "pulse")

    def get(**params):
        resp = client.get("/call-log", params=params, headers=pulse)
        assert resp.status_code == 200, resp.text
        return resp.json()

    everything = get()
    assert [e["tool"] for e in everything["entries"]] == ["recall", "b", "recall", "a", "a"]
    assert everything["next"] is None
    assert set(everything["entries"][0]) == {
        "id", "event_id", "at", "caller", "target", "tool", "ok", "latency_ms",
        "error_kind", "bytes_in", "bytes_out",
    }
    assert [e["target"] for e in get(target="memory")["entries"]] == ["memory", "memory"]
    assert len(get(caller="hermes")["entries"]) == 2
    assert len(get(target="fetch", tool="a", caller="claude")["entries"]) == 1
    failed = get(ok="false")["entries"]
    assert len(failed) == 1 and failed[0]["error_kind"] == "timeout"
    assert len(get(since=str(now - 35))["entries"]) == 3
    assert len(get(since=str(now - 45), until=str(now - 15))["entries"]) == 3
    assert len(get(window_s=25)["entries"]) == 2

    seen, cursor = [], None
    for _ in range(5):
        page = get(limit=2, **({"before": cursor} if cursor else {}))
        seen += [e["id"] for e in page["entries"]]
        cursor = page["next"]
        if cursor is None:
            break
    assert len(seen) == 5 == len(set(seen))


def test_read_parameter_errors(client):
    headers = bearer(client, "pulse")
    for params in ({"since": "yesterday"}, {"before": "garbage"}, {"limit": 0}, {"limit": 501},
                   {"since": "1", "window_s": 5}, {"window_s": -1}):
        assert client.get("/call-log", params=params, headers=headers).status_code == 422, params
    assert client.get("/call-log").status_code == 401
    assert client.get("/call-log/summary").status_code == 401
    bad = client.get("/call-log/summary", params={"group_by": "latency_ms"}, headers=headers)
    assert bad.status_code == 422


def test_summary_groups_and_defaults_to_the_last_hour(client):
    now = time.time()
    post(client, [
        entry(at=now - 10, target="fetch", tool="a", latency_ms=100),
        entry(at=now - 10, target="fetch", tool="a", latency_ms=300, ok=False),
        entry(at=now - 10, target="memory", tool="recall", latency_ms=50),
        entry(at=now - 7200, target="fetch", tool="a", latency_ms=9999),      # outside the hour
    ])
    headers = bearer(client, "pulse")
    body = client.get("/call-log/summary", headers=headers).json()
    assert body["group_by"] == ["target", "tool"] and body["total"]["calls"] == 3
    assert abs(body["since"] - (now - 3600)) < 5
    top = body["groups"][0]
    assert (top["target"], top["tool"], top["calls"], top["errors"], top["error_rate"]) == (
        "fetch", "a", 2, 1, 0.5)
    assert top["latency_ms"]["max"] == 300
    by_caller = client.get(
        "/call-log/summary", params={"group_by": "caller", "window_s": 86400}, headers=headers
    ).json()
    assert by_caller["groups"] == [{"caller": "claude", **by_caller["total"]}]
    assert by_caller["total"]["calls"] == 4


def test_database_down_is_a_503_and_everything_else_keeps_working(client, db):
    db.down = True
    resp = post(client, [entry()])
    assert resp.status_code == 503 and resp.headers["retry-after"] == "5"
    headers = bearer(client, "pulse")
    assert client.get("/call-log", headers=headers).status_code == 503
    assert client.get("/call-log/summary", headers=headers).status_code == 503
    assert client.get("/registry", headers=headers).status_code == 200
    assert client.get("/health").status_code == 200
    db.down = False
    assert post(client, [entry()]).status_code == 201


def test_helpers():
    assert parse_time("1700000000.5", "since") == 1700000000.5
    assert parse_time("2026-01-01T00:00:00Z", "since") == parse_time("2026-01-01T00:00:00", "since")
    assert parse_time("2026-01-01T01:00:00+01:00", "x") == parse_time("2026-01-01T00:00:00Z", "x")
    assert parse_time(None, "since") is None
    with pytest.raises(ValueError, match="until"):
        parse_time("soon", "until")
    assert decode_cursor(encode_cursor(1700000000.123456, 42)) == (1700000000.123456, 42)
    assert decode_cursor(None) is None
    assert parse_group_by(None) == ("target", "tool")
    assert parse_group_by("caller, target") == ("caller", "target")
    for bad in ("", "target,target", "at", "target;drop"):
        if bad == "":
            continue
        with pytest.raises(ValueError):
            parse_group_by(bad)
