"""An MCP server reached over Streamable HTTP: a Tectum module or an external peer.

The gateway is an ordinary MCP client here: it initialises, keeps the session
id if the peer hands one out, pages through tools/list and forwards tools/call.
The reply may be plain JSON or a server-sent-event body; both are read. A
session the peer has forgotten is set up again once and the request repeated.
The tool result is passed back to the caller unchanged.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .base import AUTH, REJECTED, TIMEOUT, UNREACHABLE, UPSTREAM, Target, TargetError, ToolSpec

log = logging.getLogger("tectum.gateway.mcp-peer")

PROTOCOL_VERSION = "2025-06-18"
ACCEPT = "application/json, text/event-stream"
MAX_PAGES = 50
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_CLIENT_FAULT_CODES = {-32600, -32601, -32602}

HeaderSource = Callable[[], Awaitable[dict[str, str]]]


def parse_rpc_body(content_type: str, body: str) -> dict[str, Any]:
    """The JSON-RPC response object from a JSON or event-stream body."""
    if "text/event-stream" in content_type:
        found: dict[str, Any] | None = None
        for event in body.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in event.split("\n") if line.startswith("data:"))
            if not data:
                continue
            try:
                message = json.loads(data)
            except ValueError:
                continue
            if isinstance(message, dict) and ("result" in message or "error" in message):
                found = message
        if found is None:
            raise TargetError(UPSTREAM, "peer sent an event stream with no JSON-RPC response in it")
        return found
    if not body.strip():
        return {}
    try:
        message = json.loads(body)
    except ValueError:
        raise TargetError(UPSTREAM, "peer sent a body that is not JSON") from None
    if not isinstance(message, dict):
        raise TargetError(UPSTREAM, "peer sent a JSON-RPC response that is not an object")
    return message


class McpPeer(Target):
    kind = "mcp"

    def __init__(
        self,
        name: str,
        url: str,
        client: httpx.AsyncClient,
        *,
        headers: HeaderSource | None = None,
        on_unauthorized: Callable[[], None] | None = None,
        timeout_s: float = 60.0,
    ):
        super().__init__(name)
        self.url = url
        self._client = client
        self._headers = headers
        self._on_unauthorized = on_unauthorized
        self.timeout_s = timeout_s
        self._session_id: str | None = None
        self._initialised = False
        self._next_id = 0

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "url": self.url}

    # -- transport ---------------------------------------------------------------

    async def _post(self, payload: dict[str, Any], timeout_s: float | None = None) -> httpx.Response:
        headers = {"Content-Type": "application/json", "Accept": ACCEPT}
        if self._initialised:
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._headers is not None:
            headers.update(await self._headers())
        try:
            resp = await self._client.post(
                self.url, json=payload, headers=headers, timeout=timeout_s or self.timeout_s
            )
        except httpx.TimeoutException:
            raise TargetError(TIMEOUT, f"{self.name} did not answer in time") from None
        except httpx.TransportError as exc:
            raise TargetError(UNREACHABLE, f"{self.name} is unreachable ({type(exc).__name__})") from None
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise TargetError(UPSTREAM, f"{self.name} sent an oversized response")
        return resp

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _handshake(self) -> None:
        self._session_id = None
        self._initialised = False
        resp = await self._post({
            "jsonrpc": "2.0", "id": self._id(), "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                       "clientInfo": {"name": "tectum-gateway", "version": "1"}},
        }, timeout_s=min(self.timeout_s, 15.0))
        self._check_status(resp)
        message = parse_rpc_body(resp.headers.get("content-type", ""), resp.text)
        if "error" in message:
            raise TargetError(UPSTREAM, f"{self.name} refused initialize")
        self._session_id = resp.headers.get("mcp-session-id") or None
        self._initialised = True
        try:  # peers without sessions still expect this; a failure here is not fatal
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                             timeout_s=min(self.timeout_s, 15.0))
        except TargetError:
            pass

    def _check_status(self, resp: httpx.Response) -> None:
        if resp.status_code in (401, 403):
            raise TargetError(AUTH, f"{self.name} refused the gateway's credentials (HTTP {resp.status_code})")
        if resp.status_code >= 500:
            raise TargetError(UPSTREAM, f"{self.name} answered HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise TargetError(REJECTED, f"{self.name} answered HTTP {resp.status_code}")

    async def _rpc(self, method: str, params: dict[str, Any], *, timeout_s: float | None = None,
                   _retry: bool = True) -> dict[str, Any]:
        if not self._initialised:
            await self._handshake()
        resp = await self._post(
            {"jsonrpc": "2.0", "id": self._id(), "method": method, "params": params}, timeout_s
        )
        if resp.status_code in (401, 403) and _retry and self._on_unauthorized is not None:
            self._on_unauthorized()  # e.g. drop a cached token, then try once more
            return await self._rpc(method, params, timeout_s=timeout_s, _retry=False)
        if resp.status_code in (400, 404) and _retry:
            # the peer restarted or expired our session: set it up again, once
            await self._handshake()
            return await self._rpc(method, params, timeout_s=timeout_s, _retry=False)
        self._check_status(resp)
        message = parse_rpc_body(resp.headers.get("content-type", ""), resp.text)
        error = message.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            detail = str(error.get("message") if isinstance(error, dict) else error)[:300]
            kind = REJECTED if code in _CLIENT_FAULT_CODES else UPSTREAM
            raise TargetError(kind, f"{self.name}: {detail}")
        result = message.get("result")
        if not isinstance(result, dict):
            raise TargetError(UPSTREAM, f"{self.name} sent a response with no result")
        return result

    # -- Target --------------------------------------------------------------------

    async def list_tools(self) -> list[ToolSpec]:
        found: list[ToolSpec] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            result = await self._rpc("tools/list", {"cursor": cursor} if cursor else {},
                                     timeout_s=min(self.timeout_s, 15.0))
            for tool in result.get("tools") or []:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                    continue
                schema = tool.get("inputSchema")
                found.append(ToolSpec(
                    name=tool["name"],
                    description=str(tool.get("description") or ""),
                    input_schema=schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
                    annotations=tool.get("annotations") if isinstance(tool.get("annotations"), dict) else None,
                ))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return found

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._rpc("tools/call", {"name": tool, "arguments": arguments})

    async def close(self) -> None:
        if self._session_id:
            try:
                await self._client.delete(self.url, headers={"Mcp-Session-Id": self._session_id}, timeout=3)
            except httpx.HTTPError:
                pass
        self._session_id = None
        self._initialised = False
