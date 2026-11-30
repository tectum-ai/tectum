"""OpenAPI target: fetch a spec, get one tool per operation.

    - name: inventory
      kind: openapi
      spec_url: http://inventory.example/openapi.json
      base_url: http://inventory.example      # optional; default servers[0].url
      include: ["list_*", "get_*"]            # optional glob filter on tool names
      headers_env: {X-API-Key: INVENTORY_KEY}

A tool is named after the operation's `operationId` (snake_cased), or
`<method>_<path>` without one. Path and query parameters and the properties of a
JSON request body form its arguments.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urljoin

import httpx

from .base import REJECTED, TIMEOUT, UNREACHABLE, UPSTREAM, Target, TargetError, ToolSpec
from .rest import send

METHODS = ("get", "post", "put", "patch", "delete")
MAX_SPEC_BYTES = 8 * 1024 * 1024


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    s = re.sub(r"[^A-Za-z0-9]+", "_", s)
    return re.sub(r"_+", "_", s).strip("_").lower()


@dataclass
class Operation:
    tool: str
    method: str
    path: str
    path_params: list[str] = field(default_factory=list)
    query_params: list[str] = field(default_factory=list)
    body_fields: list[str] = field(default_factory=list)


def parse_spec(spec: dict[str, Any]) -> list[tuple[Operation, ToolSpec]]:
    out: list[tuple[Operation, ToolSpec]] = []
    seen: set[str] = set()
    paths = spec.get("paths") if isinstance(spec.get("paths"), dict) else {}
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") if isinstance(item.get("parameters"), list) else []
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            op_id = op.get("operationId") or f"{method}_{str(path).strip('/') or 'root'}"
            tool = snake(str(op_id))
            if not tool or tool in seen:
                continue
            seen.add(tool)
            props: dict[str, Any] = {}
            required: set[str] = set()
            operation = Operation(tool, method.upper(), str(path))
            own = op.get("parameters") if isinstance(op.get("parameters"), list) else []
            for p in [*shared, *own]:
                if not isinstance(p, dict) or not p.get("name") or p.get("in") not in ("path", "query"):
                    continue
                name = str(p["name"])
                schema = dict(p["schema"]) if isinstance(p.get("schema"), dict) else {"type": "string"}
                if p.get("description"):
                    schema["description"] = p["description"]
                props[name] = schema
                if p["in"] == "path":
                    required.add(name)
                    operation.path_params.append(name)
                else:
                    if p.get("required"):
                        required.add(name)
                    operation.query_params.append(name)
            content = (op.get("requestBody") or {}).get("content") if isinstance(op.get("requestBody"), dict) else {}
            body = (content or {}).get("application/json") or {}
            body_schema = body.get("schema") if isinstance(body.get("schema"), dict) else {}
            for name, definition in (body_schema.get("properties") or {}).items():
                if name in props:
                    continue  # a parameter of the same name wins
                props[str(name)] = definition if isinstance(definition, dict) else {}
                operation.body_fields.append(str(name))
            required |= {r for r in body_schema.get("required") or [] if r in operation.body_fields}
            out.append((operation, ToolSpec(
                name=tool,
                description=str(op.get("summary") or op.get("description") or op_id)[:1000],
                input_schema={"type": "object", "properties": props, "required": sorted(required)},
                annotations={"readOnlyHint": method == "get"},
            )))
    return out


class OpenApiTarget(Target):
    kind = "openapi"

    def __init__(self, name: str, options: dict[str, Any], client: httpx.AsyncClient,
                 headers: dict[str, str] | None = None):
        super().__init__(name)
        self.spec_url = str(options.get("spec_url") or "")
        if not self.spec_url.startswith(("http://", "https://")):
            raise ValueError("spec_url must be an http(s) URL")
        self.base = str(options.get("base_url") or "").rstrip("/")
        self.timeout_s = float(options.get("timeout_s") or 30)
        self._include = [str(p) for p in options.get("include") or []]
        self._client = client
        self._headers = dict(headers or {})
        self._ops: dict[str, Operation] = {}

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "spec_url": self.spec_url}

    async def list_tools(self) -> list[ToolSpec]:
        """Fetch the spec again each time, so a changed API shows up as changed tools."""
        try:
            resp = await self._client.get(self.spec_url, headers=self._headers, timeout=15)
        except httpx.TimeoutException:
            raise TargetError(TIMEOUT, f"{self.name}: spec fetch timed out") from None
        except httpx.TransportError as exc:
            raise TargetError(UNREACHABLE, f"{self.name}: spec unreachable ({type(exc).__name__})") from None
        if resp.status_code != 200 or len(resp.content) > MAX_SPEC_BYTES:
            raise TargetError(UPSTREAM, f"{self.name}: spec fetch answered HTTP {resp.status_code}")
        try:
            spec = resp.json()
        except ValueError:
            raise TargetError(UPSTREAM, f"{self.name}: spec is not JSON") from None
        if not isinstance(spec, dict):
            raise TargetError(UPSTREAM, f"{self.name}: spec is not an object")
        base = self.base
        if not base:
            servers = spec.get("servers") if isinstance(spec.get("servers"), list) else []
            first = servers[0].get("url") if servers and isinstance(servers[0], dict) else ""
            base = urljoin(self.spec_url, str(first or "")).rstrip("/") if first else ""
        if not base:
            base = self.spec_url.rsplit("/", 1)[0]
        self._resolved_base = base
        parsed = parse_spec(spec)
        if self._include:
            parsed = [(o, t) for o, t in parsed if any(fnmatch.fnmatch(t.name, g) for g in self._include)]
        self._ops = {o.tool: o for o, _ in parsed}
        return [t for _, t in parsed]

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        op = self._ops.get(tool)
        if op is None:
            raise TargetError(REJECTED, f"unknown tool: {tool}")
        args = dict(arguments)
        path = op.path
        for name in op.path_params:
            if name not in args:
                raise TargetError(REJECTED, f"missing argument: {name}")
            path = path.replace("{" + name + "}", quote(str(args.pop(name)), safe=""))
        query = {k: args.pop(k) for k in op.query_params if k in args}
        body = {k: v for k, v in args.items() if k in op.body_fields} or None
        return await send(self._client, self.name, op.method, self._resolved_base + path,
                          timeout_s=self.timeout_s, params=query or None, json=body,
                          headers=self._headers)
