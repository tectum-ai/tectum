from __future__ import annotations

import re

import httpx
import pytest

from tectum_pulse.app import create_app
from tectum_pulse.config import Env
from tectum_pulse.testing import ENVIRON, MASTER_KEY, World

CSRF = re.compile(r'name="csrf" value="([^"]+)"')


class Browser:
    """An httpx client that behaves like a browser tab: keeps cookies, does not follow
    redirects unless asked, and can log in through the real form."""

    def __init__(self, app, world: World, client: httpx.AsyncClient) -> None:
        self.app, self.world, self.client = app, world, client

    async def get(self, path: str, **kw) -> httpx.Response:
        return await self.client.get(path, **kw)

    async def post(self, path: str, data: dict | None = None, **kw) -> httpx.Response:
        return await self.client.post(path, data=data or {}, **kw)

    async def token(self, path: str = "/status") -> str:
        """The CSRF token a logged-in page carries."""
        return CSRF.search((await self.get(path)).text).group(1)

    async def login(self, key: str = MASTER_KEY, next_path: str = "") -> httpx.Response:
        form = await self.get("/login" + (f"?next={next_path}" if next_path else ""))
        return await self.post("/login", {"csrf": CSRF.search(form.text).group(1), "key": key,
                                          "next": next_path})


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
async def make_browser(world):
    opened = []

    async def factory(**overrides: str) -> Browser:
        backend = httpx.AsyncClient(transport=world.transport)
        app = create_app(Env(), environ={**ENVIRON, **overrides}, http_client=backend, heartbeat=False)
        context = app.router.lifespan_context(app)
        await context.__aenter__()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pulse.test")
        opened.append((context, client, backend))
        return Browser(app, world, client)

    yield factory
    for context, client, backend in opened:
        await client.aclose()
        await context.__aexit__(None, None, None)
        await backend.aclose()


@pytest.fixture
async def browser(make_browser) -> Browser:
    return await make_browser()


@pytest.fixture
async def admin(browser) -> Browser:
    assert (await browser.login()).status_code == 303
    return browser
