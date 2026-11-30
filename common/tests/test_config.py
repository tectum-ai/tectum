import httpx
import pytest

from tectum_common import MissingSetting, require_env
from tectum_common.config import ModuleConfig, deep_merge, env_overrides

ENV = {
    "TECTUM_FETCH__WORKERS": "4",
    "TECTUM_FETCH__SOURCES__RSS": "false",
    "TECTUM_FETCH__LABEL": "plain text",
    "TECTUM_MEMORY__TTL": "9",
    "TECTUM_ROOT_KEY": "not-an-override",
}


def test_env_overrides_are_scoped_and_typed():
    assert env_overrides("fetch", ENV) == {
        "workers": 4, "sources": {"rss": False}, "label": "plain text",
    }


def test_deep_merge_does_not_mutate():
    base = {"a": {"b": 1, "c": 2}, "d": 1}
    assert deep_merge(base, {"a": {"b": 9}, "e": 3}) == {"a": {"b": 9, "c": 2}, "d": 1, "e": 3}
    assert base == {"a": {"b": 1, "c": 2}, "d": 1}


def test_precedence_defaults_then_core_then_env():
    cfg = ModuleConfig(
        "fetch", {"workers": 1, "per_host_rps": 1, "sources": {"rss": True, "web": True}}, ENV
    )
    assert cfg.value["workers"] == 4 and cfg.value["per_host_rps"] == 1 and not cfg.from_core
    assert cfg.apply_core({"workers": 2, "per_host_rps": 5, "sources": {"web": False}}) is True
    assert cfg.value == {
        "workers": 4, "per_host_rps": 5, "sources": {"rss": False, "web": False},
        "label": "plain text",
    }
    assert cfg.from_core


async def test_refresh_keeps_current_config_when_core_fails():
    state = {"mode": "down"}

    def handler(request):
        if state["mode"] == "down":
            raise httpx.ConnectTimeout("t", request=request)
        if state["mode"] == "503":
            return httpx.Response(503, json={"detail": "config unavailable"})
        assert request.headers["authorization"] == "Bearer tok"
        return httpx.Response(200, json={"name": "fetch", "config": {"workers": 7}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = ModuleConfig("fetch", {"workers": 1}, {})
    assert await cfg.refresh(client, "http://core.test", "tok") is False
    state["mode"] = "503"
    assert await cfg.refresh(client, "http://core.test", "tok") is False
    assert cfg.value == {"workers": 1}
    state["mode"] = "up"
    assert await cfg.refresh(client, "http://core.test", "tok") is True
    assert cfg.value == {"workers": 7}


def test_require_env_names_the_variable_and_no_value():
    assert require_env("X", {"X": " v "}) == "v"
    for env in ({}, {"X": ""}, {"X": "   "}):
        with pytest.raises(MissingSetting) as err:
            require_env("X", env)
        assert "X" in str(err.value) and err.value.name == "X"
