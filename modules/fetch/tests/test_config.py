import pytest
from tectum_common import MissingSetting

from tectum_fetch.config import config_view, load_env
from tectum_fetch.manifest import build_manifest



def test_boot_fails_naming_the_missing_variable():
    with pytest.raises(MissingSetting, match="TECTUM_MODULE_SECRET"):
        load_env({})
    with pytest.raises(RuntimeError, match="per_host_rps"):
        load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4, "TECTUM_FETCH__PER_HOST_RPS": "-1"})
    env = load_env({"TECTUM_MODULE_SECRET": "module-sec-s7" * 4})
    assert env.port == 4730 and "sss" not in repr(env)


def test_intent_model_endpoint_is_a_named_endpoint_resolved_by_core():
    view = config_view({})
    assert view().intent_model.target() is None
    view.source.apply_core({"intent_model": {"endpoint": "ghost", "model": "m"}})
    assert view().intent_model.target() is None  # a name core could not resolve: model stays off
    view.source.apply_core({"intent_model": {"model": "m", "endpoint": {
        "name": "big", "kind": "openai", "url": "http://big.test/v1/"}}})
    assert view().intent_model.target() == ("openai", "http://big.test/v1")
    view.source.apply_core({"intent_model": {"endpoint": {"name": "x", "kind": "ollama", "url": "http://x"}}})
    assert view().intent_model.target() is None  # no model named


def test_config_order_defaults_then_core_then_env_and_bad_sections_are_ignored():
    view = config_view({"TECTUM_FETCH__PER_HOST_RPS": "4",
                        "TECTUM_FETCH__INTENT_MODEL__MODEL": "from-env"})
    assert view().per_host_rps == 4 and view().http_retries == 2
    view.source.apply_core({"per_host_rps": 9, "http_retries": 1, "unknown_key": True,
                            "intent_model": {"endpoint": {"kind": "ollama", "url": "http://m"},
                                             "model": "from-core"}})
    cfg = view()
    assert (cfg.per_host_rps, cfg.http_retries) == (4, 1) and view.error is None
    assert (cfg.intent_model.target(), cfg.intent_model.model) == (("ollama", "http://m"), "from-env")
    # Core serving something invalid must not take the module down or change its settings.
    view.source.apply_core({"http_retries": "many"})
    assert view().http_retries == 1 and "http_retries" in view.error
    view.source.apply_core({"http_retries": 0})
    assert view().http_retries == 0 and view.error is None


def test_manifest_matches_the_contract():
    manifest = build_manifest().to_dict()
    assert manifest["name"] == "fetch" and manifest["port"] == 4730
    assert manifest["schema"] == "tectum_fetch" and manifest["capabilities"] == ["cpu"]
    assert manifest["needs"] == ["db"] and manifest["tools"] == ["fetch_sources", "fetch_status"]
    assert "per_host_rps" in manifest["config_schema"]["properties"]
