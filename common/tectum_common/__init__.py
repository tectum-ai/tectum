"""Shared building blocks for Tectum modules. See docs/MODULE_CONTRACT.md.

The names below are imported on first use, not when the package is imported, so that
`tectum_common.siteconfig` and the CLI (`python -m tectum_common.cli`) need only the
standard library and ruamel.yaml, not the service stack.
"""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.1.0"

_LAZY = {
    "create_module_app": ".app",
    "Authenticator": ".auth",
    "Principal": ".auth",
    "Manifest": ".manifest",
    "McpServer": ".mcp",
    "ToolError": ".mcp",
    "ModuleRuntime": ".runtime",
    "run_worker": ".runtime",
    "MissingSetting": ".settings",
    "require_env": ".settings",
}

__all__ = sorted(_LAZY)


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module 'tectum_common' has no attribute {name!r}")
    value = getattr(importlib.import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *_LAZY])
