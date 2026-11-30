"""REST target: endpoints declared in tectum.yaml become tools.

    gateway:
      external:
        - name: search
          kind: rest
          url: http://search.example:8080
          headers_env: {Authorization: SEARCH_AUTH_HEADER}
          tools:
            - name: query
              description: Search the web
              method: GET
              path: /search
              params: {q: "{query}", format: json}
              args:
                query: {type: string, description: Search query}

`{arg}` placeholders in `path`, `params`, `body` and `headers` are filled from the
call's arguments; a value placed in the path is percent-encoded. An argument
with a `default` is optional.
"""

from __future__ import annotations

import string
from typing import Any
from urllib.parse import quote

import httpx

from .base import (
    MAX_ERROR_TEXT, REJECTED, TIMEOUT, UNREACHABLE, UPSTREAM, Target, TargetError, ToolSpec, text_result,
)

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
METHODS = {"GET", "HEAD"} | MUTATING


def fill(template: Any, args: dict[str, Any], *, encode: bool = False) -> Any:
    """Substitute {placeholders}, recursing into lists and dicts. A template that is
    exactly "{x}" yields the raw value, so numbers and booleans keep their type."""
    if isinstance(template, str):
        try:
            fields = [name for _, name, _, _ in string.Formatter().parse(template) if name]
        except ValueError:
            raise TargetError(REJECTED, "malformed template in the target's configuration") from None
        missing = [f for f in fields if f not in args]
        if missing:
            raise TargetError(REJECTED, f"missing argument: {missing[0]}")
        if not encode and len(fields) == 1 and template == "{" + fields[0] + "}":
            return args[fields[0]]
        values = {f: quote(str(args[f]), safe="") if encode else args[f] for f in fields}
        try:
            return template.format_map(values)
        except (IndexError, KeyError, ValueError):
            raise TargetError(REJECTED, "malformed template in the target's configuration") from None
    if isinstance(template, dict):
        return {k: fill(v, args, encode=encode) for k, v in template.items()}
    if isinstance(template, list):
        return [fill(v, args, encode=encode) for v in template]
    return template


def schema_for(arg_defs: Any) -> dict[str, Any]:
    props: dict[str, Any] = {}
    required: list[str] = []
    for name, spec in (arg_defs if isinstance(arg_defs, dict) else {}).items():
        spec = dict(spec) if isinstance(spec, dict) else {"type": str(spec or "string")}
        spec.setdefault("type", "string")
        props[str(name)] = spec
        if "default" not in spec:
            required.append(str(name))
    return {"type": "object", "properties": props, "required": required}


async def send(client: httpx.AsyncClient, name: str, method: str, url: str, *, timeout_s: float,
               **kwargs: Any) -> dict[str, Any]:
    """One HTTP call turned into a tool result. 5xx and transport faults raise (breaker);
    4xx comes back as a tool error the caller can read."""
    try:
        resp = await client.request(method, url, timeout=timeout_s, **kwargs)
    except httpx.TimeoutException:
        raise TargetError(TIMEOUT, f"{name} did not answer in time") from None
    except httpx.TransportError as exc:
        raise TargetError(UNREACHABLE, f"{name} is unreachable ({type(exc).__name__})") from None
    if resp.status_code >= 500:
        raise TargetError(UPSTREAM, f"{name} answered HTTP {resp.status_code}")
    if resp.status_code >= 400:
        return text_result(f"HTTP {resp.status_code}: {resp.text[:MAX_ERROR_TEXT]}", is_error=True)
    try:
        return text_result(resp.json())
    except ValueError:
        return text_result(resp.text)


class RestTarget(Target):
    kind = "rest"

    def __init__(self, name: str, options: dict[str, Any], client: httpx.AsyncClient,
                 headers: dict[str, str] | None = None):
        super().__init__(name)
        base = str(options.get("url") or "").rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValueError("url must be an http(s) URL")
        self.base = base
        self.timeout_s = float(options.get("timeout_s") or 30)
        self._client = client
        self._headers = {"Accept": "application/json", **(headers or {})}
        self._defs: dict[str, dict[str, Any]] = {}
        for item in options.get("tools") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
                method = str(item.get("method") or "GET").upper()
                if method not in METHODS:
                    raise ValueError(f"tool {item['name']}: unsupported method {method}")
                self._defs[item["name"]] = {**item, "method": method}
        if not self._defs:
            raise ValueError("a rest target needs at least one entry under tools")

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "url": self.base}

    async def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=name,
                description=str(d.get("description") or f"{d['method']} {d.get('path', '/')}"),
                input_schema=schema_for(d.get("args")),
                annotations={"readOnlyHint": d["method"] not in MUTATING},
            )
            for name, d in self._defs.items()
        ]

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        d = self._defs.get(tool)
        if d is None:
            raise TargetError(REJECTED, f"unknown tool: {tool}")
        arg_defs = d.get("args") if isinstance(d.get("args"), dict) else {}
        merged = {k: v["default"] for k, v in arg_defs.items() if isinstance(v, dict) and "default" in v}
        merged.update(arguments)
        path = fill(str(d.get("path") or "/"), merged, encode=True)
        params = fill(d.get("params") or {}, merged)
        body = fill(d["body"], merged) if d.get("body") is not None else None
        headers = {**self._headers, **{str(k): str(v) for k, v in fill(d.get("headers") or {}, merged).items()}}
        return await send(self._client, self.name, d["method"], self.base + path,
                          timeout_s=self.timeout_s, params=params or None, json=body, headers=headers)
