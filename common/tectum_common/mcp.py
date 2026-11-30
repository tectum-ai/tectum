"""MCP server helper (contract section 8): `POST /mcp`, Streamable HTTP.

    mcp = McpServer("fetch", "0.1.0")

    @mcp.tool(description="Fetch sources for a question.",
              input_schema={"type": "object", "required": ["query"],
                            "properties": {"query": {"type": "string"}}})
    async def fetch_sources(args, ctx):
        return {"job_id": 7}            # dict/list -> JSON text + structuredContent

    mcp.mount(app)                      # bearer auth, metrics, manifest check

Each JSON-RPC request gets one `application/json` response; there is no SSE
stream and no session state, so any replica can answer any call. Implements
initialize, ping, tools/list and tools/call; notifications are accepted.
A handler raises ToolError for a failure the caller should see.
"""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .auth import Principal

log = logging.getLogger("tectum.mcp")

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_BATCH = 50

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


class ToolError(Exception):
    """A tool failed in a way the caller should be told about (isError: true)."""


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ToolContext:
    principal: Principal | None  # who is calling (token `sub`)
    request: Request | None


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[..., Any]
    wants_ctx: bool


def check_arguments(schema: dict[str, Any], args: Any) -> str | None:
    """Shallow check of tool arguments: required keys, top-level types, unknown keys.

    Returns a message, or None when acceptable. Deliberately not a full JSON Schema
    validator; handlers still own the meaning of their input.
    """
    if not isinstance(args, dict):
        return "arguments must be an object"
    for key in schema.get("required") or []:
        if key not in args:
            return f"missing required argument: {key}"
    props = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            return f"unknown argument: {extra[0]}"
    for key, value in args.items():
        expected = props.get(key, {}).get("type") if isinstance(props.get(key), dict) else None
        types = _JSON_TYPES.get(expected) if isinstance(expected, str) else None
        if types is None:
            continue
        if isinstance(value, bool) and expected != "boolean" or not isinstance(value, types):
            return f"argument {key} must be of type {expected}"
    return None


def _to_result(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {"content": [{"type": "text", "text": value}], "isError": False}
    text = json.dumps(value, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
    if isinstance(value, dict):
        out["structuredContent"] = json.loads(text)
    return out


def _error_result(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


class McpServer:
    def __init__(self, name: str, version: str, *, instructions: str | None = None):
        self.name = name
        self.version = version
        self.instructions = instructions
        self._tools: dict[str, _Tool] = {}
        self._on_call: Callable[[str, str], None] | None = None

    # -- registration ----------------------------------------------------------------

    def tool(
        self,
        name: str | None = None,
        *,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register `fn(args)` or `fn(args, ctx)`, sync or async."""

        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            if tool_name in self._tools:
                raise ValueError(f"tool {tool_name} is already registered")
            schema = dict(input_schema or {"type": "object", "properties": {}})
            schema.setdefault("type", "object")
            self._tools[tool_name] = _Tool(
                name=tool_name,
                description=description or (inspect.getdoc(fn) or ""),
                input_schema=schema,
                handler=fn,
                wants_ctx=len(inspect.signature(fn).parameters) >= 2,
            )
            return fn

        return register

    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    # -- protocol --------------------------------------------------------------------

    async def _call_tool(self, params: Any, ctx: ToolContext) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            raise _RpcError(INVALID_PARAMS, "tools/call needs params.name")
        tool = self._tools.get(params["name"])
        if tool is None:
            raise _RpcError(INVALID_PARAMS, f"unknown tool: {params['name']}")
        args = params.get("arguments")
        if args is None:
            args = {}
        status = "error"
        try:
            problem = check_arguments(tool.input_schema, args)
            if problem is not None:
                return _error_result(problem)
            try:
                value = tool.handler(args, ctx) if tool.wants_ctx else tool.handler(args)
                if inspect.isawaitable(value):
                    value = await value
            except ToolError as exc:
                return _error_result(str(exc))
            except Exception as exc:  # noqa: BLE001 - a tool bug must not become a 500
                log.exception("tool raised", extra={"tool": tool.name, "error": type(exc).__name__})
                return _error_result(f"{tool.name} failed: internal error")
            status = "ok"
            return _to_result(value)
        finally:
            if self._on_call is not None:
                self._on_call(tool.name, status)
            if ctx.request is not None:   # for the module's call record (open LAN)
                seen = getattr(ctx.request.state, "tectum_tools", None) or []
                seen.append((tool.name, status == "ok"))
                ctx.request.state.tectum_tools = seen

    async def _dispatch(self, method: str, params: Any, ctx: ToolContext) -> dict[str, Any]:
        if method == "initialize":
            wanted = params.get("protocolVersion") if isinstance(params, dict) else None
            result: dict[str, Any] = {
                "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            }
            if self.instructions:
                result["instructions"] = self.instructions
            return result
        if method == "ping":
            return {}
        if method == "tools/list":
            return {
                "tools": [
                    {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
                    for t in self._tools.values()
                ]
            }
        if method == "tools/call":
            return await self._call_tool(params, ctx)
        raise _RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    async def handle_message(self, message: Any, ctx: ToolContext) -> dict[str, Any] | None:
        """Handle one JSON-RPC message. Returns the response, or None for a notification."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _rpc_error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        method, msg_id = message.get("method"), message.get("id")
        if not isinstance(method, str):
            if "result" in message or "error" in message:
                return None  # a client's reply to us; we never ask, so nothing to do
            return _rpc_error(msg_id, INVALID_REQUEST, "missing method")
        if "id" not in message or msg_id is None:
            return None  # notification (e.g. notifications/initialized)
        if isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
            return _rpc_error(None, INVALID_REQUEST, "id must be a string or integer")
        try:
            result = await self._dispatch(method, message.get("params"), ctx)
        except _RpcError as exc:
            return _rpc_error(msg_id, exc.code, exc.message)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    async def handle_http(self, request: Request, principal: Principal | None = None) -> Response:
        version = request.headers.get("mcp-protocol-version")
        if version and version not in PROTOCOL_VERSIONS:
            return JSONResponse(
                _rpc_error(None, INVALID_REQUEST, f"unsupported protocol version: {version}"),
                status_code=400,
            )
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return JSONResponse(_rpc_error(None, INVALID_REQUEST, "body too large"), status_code=413)
        try:
            payload = json.loads(raw)
        except ValueError:
            return JSONResponse(_rpc_error(None, PARSE_ERROR, "invalid JSON"), status_code=400)
        ctx = ToolContext(principal=principal, request=request)
        if isinstance(payload, list):  # batches exist in protocol 2025-03-26
            if not payload or len(payload) > MAX_BATCH:
                return JSONResponse(
                    _rpc_error(None, INVALID_REQUEST, "bad batch size"), status_code=400
                )
            replies = [r for m in payload if (r := await self.handle_message(m, ctx)) is not None]
            return JSONResponse(replies) if replies else Response(status_code=202)
        reply = await self.handle_message(payload, ctx)
        return JSONResponse(reply) if reply is not None else Response(status_code=202)

    # -- wiring ----------------------------------------------------------------------

    def mount(self, app: FastAPI, path: str = "/mcp") -> None:
        """Add the endpoint to an app made by create_module_app."""
        runtime = app.state.tectum
        declared = sorted(runtime.manifest.tools)
        if declared != self.tool_names():
            raise ValueError(
                f"manifest.tools {declared} does not match the registered MCP tools {self.tool_names()}"
            )
        self._on_call = runtime.metrics.observe_tool

        @app.post(path)
        async def _mcp(request: Request, principal: Principal = Depends(runtime.auth)) -> Response:
            return await self.handle_http(request, principal)

        @app.get(path)
        async def _mcp_no_stream(_: Principal = Depends(runtime.auth)) -> Response:
            # No server-initiated stream is offered; the spec asks for 405 in that case.
            return Response(status_code=405, headers={"Allow": "POST"})


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
