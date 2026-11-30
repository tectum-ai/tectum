"""Fixtures for the gateway tests. Helpers live in helpers_gateway.py."""

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers_gateway import (  # noqa: E402
    ENV, GATEWAY_KEY, GATEWAY_SECRET, FakeCore, Router, make_echo_module,
)
from tectum_gateway.app import create_gateway_app  # noqa: E402


@pytest.fixture
def core():
    return FakeCore()


@pytest.fixture
def router(core):
    return Router({
        "core.test": httpx.MockTransport(core.handle),
        "echo.test": httpx.ASGITransport(app=make_echo_module()),
    })


@pytest.fixture
def make_gateway(core, router):
    made = []

    def _make(environ=None, **kw):
        client = httpx.AsyncClient(transport=router, timeout=5)
        app = create_gateway_app(
            gateway_key=GATEWAY_KEY, secret=GATEWAY_SECRET, environ={**ENV, **(environ or {})},
            core_url="http://core.test", http_client=client, run_loops=False,
            configure_logging=False, heartbeat_interval_s=3600, instance="gateway-test", **kw,
        )
        made.append(client)
        return app

    return _make
