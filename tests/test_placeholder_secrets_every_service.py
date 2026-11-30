"""Every service refuses to start on an empty or placeholder secret.

The refusal names the variable, says to run ./tectum init, and never contains the
value. Each service is built the way its container builds it, with no LAN, GPU or
database.
"""

from __future__ import annotations

import importlib

import pytest

from tectum_common.settings import BadSetting, MissingSetting

PLACEHOLDERS = ["changeme", "CHANGE_ME_PLEASE", "<your-secret>", "password", "x" * 48, "short-123"]
REAL = "a-real-secret-for-these-tests-0123456789"
MODULES = ["fetch", "memory", "sense", "pulse", "arbiter", "reason"]


def refused(exc: BaseException, name: str, value: str) -> bool:
    text = str(exc)
    return name in text and "./tectum init" in text and (not value or value not in text)


@pytest.mark.parametrize("value", PLACEHOLDERS)
@pytest.mark.parametrize("module", MODULES)
def test_each_module_refuses_a_placeholder_secret(module, value):
    load_env = importlib.import_module(f"tectum_{module}.config").load_env
    with pytest.raises(BadSetting) as err:
        load_env({"TECTUM_MODULE_SECRET": value})
    assert refused(err.value, "TECTUM_MODULE_SECRET", value)


@pytest.mark.parametrize("module", MODULES)
def test_each_module_refuses_an_empty_secret(module):
    load_env = importlib.import_module(f"tectum_{module}.config").load_env
    with pytest.raises(MissingSetting) as err:
        load_env({"TECTUM_MODULE_SECRET": "  "})
    assert refused(err.value, "TECTUM_MODULE_SECRET", "")


@pytest.mark.parametrize("value", PLACEHOLDERS)
@pytest.mark.parametrize("name", ["TECTUM_MODULE_SECRET", "TECTUM_GATEWAY_KEY"])
def test_the_gateway_refuses_a_placeholder(name, value):
    from tectum_gateway.app import create_gateway_app

    good = {"TECTUM_MODULE_SECRET": REAL, "TECTUM_GATEWAY_KEY": REAL[::-1] + "-gw"}
    with pytest.raises(BadSetting) as err:
        create_gateway_app(environ={**good, name: value}, configure_logging=False)
    assert refused(err.value, name, value)


@pytest.mark.parametrize("value", PLACEHOLDERS)
@pytest.mark.parametrize("name", ["TECTUM_ROOT_KEY", "TECTUM_DB_PASSWORD", "TECTUM_SECRET_FETCH"])
def test_core_refuses_a_placeholder(name, value):
    from tectum_core.app import build_from_env

    good = {"TECTUM_ROOT_KEY": REAL, "TECTUM_DB_PASSWORD": REAL[::-1]}
    with pytest.raises(BadSetting) as err:
        build_from_env({**good, name: value})
    assert refused(err.value, name, value)


def test_the_shared_runtime_refuses_a_placeholder():
    from tectum_common.runtime import ModuleRuntime
    from tectum_common.manifest import Manifest

    manifest = Manifest(name="weather", version="0", port=4799, capabilities=("cpu",),
                        needs=(), tools=())
    with pytest.raises(BadSetting) as err:
        ModuleRuntime(manifest, environ={"TECTUM_MODULE_SECRET": "changeme",
                                         "CORE_URL": "http://127.0.0.1:1"})
    assert refused(err.value, "TECTUM_MODULE_SECRET", "changeme")
