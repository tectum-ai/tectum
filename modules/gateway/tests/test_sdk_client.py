"""The official MCP Python SDK client against the gateway, over a real loopback socket."""

import asyncio
import contextlib
import socket

import httpx
import pytest
import uvicorn
from mcp import ClientSession, types
from mcp.client.streamable_http import streamablehttp_client

from helpers_gateway import GATEWAY_KEY, SCOPED_KEY


@contextlib.asynccontextmanager
async def served(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)


@contextlib.asynccontextmanager
async def sdk_session(url, key, on_message=None):
    async with streamablehttp_client(f"{url}/mcp", headers={"Authorization": f"Bearer {key}"}) as (r, w, _):
        async with ClientSession(r, w, message_handler=on_message) as session:
            yield session


async def test_sdk_client_lists_calls_and_hears_list_changed(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    app = make_gateway()
    gw = app.state.gateway
    notices = asyncio.Queue()

    async def on_message(message):
        if isinstance(message, types.ServerNotification) and isinstance(
            message.root, types.ToolListChangedNotification
        ):
            notices.put_nowait("list_changed")

    async with served(app) as url:
        await gw.tick()
        async with sdk_session(url, GATEWAY_KEY, on_message) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "tectum-gateway" and init.capabilities.tools.listChanged is True
            tools = (await session.list_tools()).tools
            assert [t.name for t in tools] == ["echo__echo", "echo__add", "echo__fail", "echo__whoami"]
            assert tools[1].inputSchema["required"] == ["a", "b"]

            result = await session.call_tool("echo__add", {"a": 20, "b": 22})
            assert result.isError is False and result.structuredContent == {"sum": 42}
            assert result.content[0].text == '{"sum": 42}'
            failed = await session.call_tool("echo__fail", {})
            assert failed.isError is True and failed.content[0].text == "this tool always fails"

            await asyncio.sleep(0.2)               # let the client open its notification stream
            core.remove_module("echo")
            await gw.tick()
            assert await asyncio.wait_for(notices.get(), timeout=5) == "list_changed"
            assert (await session.list_tools()).tools == []

            core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
            await gw.tick()
            assert await asyncio.wait_for(notices.get(), timeout=5) == "list_changed"
            assert len((await session.list_tools()).tools) == 4


async def test_sdk_client_without_a_valid_key_gets_http_401(make_gateway):
    async with served(make_gateway()) as url:
        async with httpx.AsyncClient() as raw:
            resp = await raw.post(f"{url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert resp.status_code == 401 and "www-authenticate" in resp.headers
        with pytest.raises(BaseException) as err:
            async with sdk_session(url, "not-the-key-not-the-key-not-the-key") as session:
                await session.initialize()
        assert "401" in repr(err.value) or "401" in "".join(
            repr(e) for e in getattr(err.value, "exceptions", []))


async def test_two_sdk_clients_with_different_keys_see_different_tools(make_gateway, core):
    core.add_module("echo", tools=("echo", "add", "fail", "whoami"))
    core.config = {"keys": [{"label": "reader", "key_env": "READER_KEY", "namespaces": ["nothing_here"]}]}
    app = make_gateway()
    gw = app.state.gateway
    async with served(app) as url:
        gw.rt.config.apply_core(core.config)
        await gw.tick()
        async with sdk_session(url, GATEWAY_KEY) as master, sdk_session(url, SCOPED_KEY) as reader:
            await master.initialize()
            await reader.initialize()
            assert len((await master.list_tools()).tools) == 4
            assert (await reader.list_tools()).tools == []
            denied = await reader.call_tool("echo__echo", {"text": "x"})
            assert denied.isError is True
