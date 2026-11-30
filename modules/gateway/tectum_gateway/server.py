"""The client-facing MCP endpoint, built on the official MCP SDK.

One Streamable-HTTP endpoint (`/mcp`). Tools are whatever the target set holds
right now, filtered to what the caller may use; when the set changes, every
connected session is sent notifications/tools/list_changed.

Authentication happens in the ASGI wrapper, before the SDK sees the request: a
request without an acceptable credential gets `401` and `WWW-Authenticate`. It
is never turned into an MCP-level error inside a `200`. The same endpoint serves
the LAN listener (open or keyed) and the edge listener (Access only); see auth.py.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Callable
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from .auth import AuthFailed, Caller, ClientAuth
from .connectors import text_result
from .dispatch import Dispatcher
from .settings import GatewaySettings

log = logging.getLogger("tectum.gateway.mcp")

CALLER_KEY = "tectum.caller"
INSTRUCTIONS = (
    "Tectum gateway. Every tool is named <target>__<tool>, where the target is a Tectum "
    "module or an external service. The list changes as targets come and go."
)


class _Server(Server):
    """Advertises tools.listChanged; the session manager builds its options without arguments."""

    def create_initialization_options(self, notification_options=None, experimental_capabilities=None):
        return super().create_initialization_options(
            notification_options or NotificationOptions(tools_changed=True),
            experimental_capabilities or {},
        )


class GatewayMcp:
    def __init__(self, dispatcher: Dispatcher, version: str, *, session_idle_timeout_s: float = 1800.0):
        self.dispatcher = dispatcher
        self.server = _Server("tectum-gateway", version=version, instructions=INSTRUCTIONS)
        self.server.request_handlers[types.ListToolsRequest] = self._list_tools
        self.server.request_handlers[types.CallToolRequest] = self._call_tool
        self.manager = StreamableHTTPSessionManager(
            app=self.server,
            json_response=True,
            stateless=False,
            # Host and Origin are checked in McpEndpoint against the live settings.
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            session_idle_timeout=session_idle_timeout_s,
        )
        self._sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._notify_tasks: set[asyncio.Task[Any]] = set()

    def _caller(self) -> Caller:
        ctx = self.server.request_context
        try:
            self._sessions.add(ctx.session)
        except TypeError:
            pass
        caller = ctx.request.scope.get(CALLER_KEY) if ctx.request is not None else None
        if not isinstance(caller, Caller):
            # Unreachable through McpEndpoint; refuse rather than guess an identity.
            raise McpError(types.ErrorData(code=types.INVALID_REQUEST, message="unauthenticated"))
        return caller

    async def _list_tools(self, _req: types.ListToolsRequest) -> types.ServerResult:
        caller = self._caller()
        tools = []
        for qualified, spec in self.dispatcher.visible_tools(caller):
            try:
                tools.append(types.Tool(
                    name=qualified,
                    description=spec.description or None,
                    inputSchema=spec.input_schema,
                    annotations=types.ToolAnnotations(**spec.annotations) if spec.annotations else None,
                ))
            except Exception:  # noqa: BLE001 - one malformed tool definition must not hide the rest
                log.warning("tool definition skipped", extra={"tool": qualified})
        return types.ServerResult(types.ListToolsResult(tools=tools))

    async def _call_tool(self, req: types.CallToolRequest) -> types.ServerResult:
        caller = self._caller()
        result = await self.dispatcher.call(caller, req.params.name, req.params.arguments or {})
        try:
            return types.ServerResult(types.CallToolResult.model_validate(result))
        except Exception:  # noqa: BLE001 - a target returned something that is not a tool result
            fallback = text_result(result.get("content") if isinstance(result, dict) else result,
                                   is_error=bool(isinstance(result, dict) and result.get("isError")))
            return types.ServerResult(types.CallToolResult.model_validate(fallback))

    def notify_tools_changed(self) -> None:
        """Tell every live session the tool list changed. Safe to call from sync code in the loop."""
        for session in list(self._sessions):
            task = asyncio.ensure_future(self._notify(session))
            self._notify_tasks.add(task)
            task.add_done_callback(self._notify_tasks.discard)

    @staticmethod
    async def _notify(session: Any) -> None:
        try:
            async with asyncio.timeout(5):
                await session.send_tool_list_changed()
        except Exception:  # noqa: BLE001 - the session has gone; nothing to tell
            pass


class McpEndpoint:
    """ASGI app for /mcp: host/origin policy, then authentication, then the SDK.

    `edge=True` is the edge listener's: only a Cloudflare Access assertion is accepted."""

    def __init__(self, gateway_mcp: GatewayMcp, auth: ClientAuth, settings: Callable[[], GatewaySettings],
                 *, edge: bool = False):
        self._mcp = gateway_mcp
        self._auth = auth
        self._settings = settings
        self._edge = edge

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        headers = Headers(scope=scope)
        settings = self._settings()
        if settings.allowed_hosts and (headers.get("host") or "").lower() not in settings.allowed_hosts:
            await JSONResponse({"error": "host not allowed"}, status_code=421)(scope, receive, send)
            return
        origin = headers.get("origin")
        if origin and settings.allowed_origins and origin not in settings.allowed_origins:
            await JSONResponse({"error": "origin not allowed"}, status_code=403)(scope, receive, send)
            return
        try:
            if self._edge:
                caller = await self._auth.authenticate_edge(headers)
            else:
                client = scope.get("client")
                caller = await self._auth.authenticate(headers, client_host=client[0] if client else None)
        except AuthFailed as exc:
            await JSONResponse(
                {"error": "unauthorized", "detail": exc.message},
                status_code=401,
                headers={"WWW-Authenticate": exc.challenge()},
            )(scope, receive, send)
            return
        scope[CALLER_KEY] = caller
        await self._mcp.manager.handle_request(scope, receive, send)
