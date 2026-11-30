"""What every target looks like to the gateway.

A target has a name (the namespace in `<name>__<tool>`), can list its tools and
can run one. A call returns an MCP tool result (`content`, `isError`,
optionally `structuredContent`). Something going wrong on the way to the
backend raises TargetError with a kind the breaker and the call log understand.
"""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from typing import Any

SEP = "__"

# TargetError kinds. The first three mean "the backend is in trouble" and count
# towards its circuit breaker; the rest are answers about this one call.
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
UPSTREAM = "upstream_error"
AUTH = "upstream_auth"
REJECTED = "rejected"
BLOCKED = "blocked"
BREAKER_KINDS = frozenset({TIMEOUT, UNREACHABLE, UPSTREAM})

MAX_ERROR_TEXT = 500


class TargetError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class ToolSpec:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    annotations: dict[str, Any] | None = None

    def fingerprint(self) -> str:
        return json.dumps([self.name, self.description, self.input_schema, self.annotations],
                          sort_keys=True, default=str)


def qualify(target: str, tool: str) -> str:
    return f"{target}{SEP}{tool}"


def split_qualified(name: str) -> tuple[str, str]:
    target, _, tool = name.partition(SEP)
    return target, tool


def text_result(value: Any, *, is_error: bool = False) -> dict[str, Any]:
    """Wrap a plain value as an MCP tool result."""
    if isinstance(value, str):
        return {"content": [{"type": "text", "text": value}], "isError": is_error}
    text = json.dumps(value, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if isinstance(value, dict) and not is_error:
        out["structuredContent"] = json.loads(text)
    return out


class ToolFilter:
    """Which of a target's tools are offered: `allow_tools` and `deny_tools` on an external
    entry, as shell-style patterns (`list_*`). Deny wins. A tool that is filtered out is
    neither listed nor callable; to a client it does not exist."""

    def __init__(self, allow: Any = None, deny: Any = None):
        for value in (allow, deny):
            if value is not None and not (isinstance(value, list) and all(isinstance(p, str) and p for p in value)):
                raise ValueError("allow_tools and deny_tools must be lists of name patterns")
        self.allow: tuple[str, ...] | None = tuple(allow) if allow is not None else None
        self.deny: tuple[str, ...] = tuple(deny or ())

    def __bool__(self) -> bool:
        return self.allow is not None or bool(self.deny)

    def offers(self, tool: str) -> bool:
        if any(fnmatch.fnmatchcase(tool, pattern) for pattern in self.deny):
            return False
        return self.allow is None or any(fnmatch.fnmatchcase(tool, pattern) for pattern in self.allow)


class Filtered:
    """A target with a ToolFilter in front of it. Everything else passes through."""

    def __init__(self, target: "Target", tools: ToolFilter):
        self._target, self._tools = target, tools

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)

    async def list_tools(self) -> list[ToolSpec]:
        return [spec for spec in await self._target.list_tools() if self._tools.offers(spec.name)]

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._tools.offers(tool):
            raise TargetError(REJECTED, f"unknown tool: {tool}")
        return await self._target.call(tool, arguments)

    async def close(self) -> None:
        await self._target.close()

    def describe(self) -> dict[str, Any]:
        out = dict(self._target.describe())
        if self._tools.allow is not None:
            out["allow_tools"] = list(self._tools.allow)
        if self._tools.deny:
            out["deny_tools"] = list(self._tools.deny)
        return out


class Target:
    """Base class. Subclasses set `kind` and implement list_tools and call."""

    kind = "base"

    def __init__(self, name: str):
        self.name = name

    async def list_tools(self) -> list[ToolSpec]:
        raise NotImplementedError

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def close(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        """Non-secret facts for /status."""
        return {"kind": self.kind}
