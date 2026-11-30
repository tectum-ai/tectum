"""Shared, read-only helpers for the host agent and the host control socket.
Python standard library only (these run on the host, outside any virtualenv)."""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request
from typing import Any, Callable

Runner = Callable[[list[str], float], "tuple[int, str]"]
UNIT_NAME = re.compile(r"^[A-Za-z0-9@_.:-]{1,128}$")
UNIT_PROPS = ("Id", "ActiveState", "SubState", "Result", "NRestarts", "ExecMainStartTimestamp",
              "ExecMainStatus", "ActiveEnterTimestamp", "InactiveEnterTimestamp", "MemoryCurrent",
              "MemoryHigh", "MemoryMax", "MemorySwapMax", "MemorySwapCurrent", "ControlGroup",
              "LoadState", "UnitFileState", "MainPID")


def run(args: list[str], timeout_s: float = 10.0) -> tuple[int, str]:
    """Run a program, no shell, hard timeout. (exit code, stdout+stderr)."""
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s)
    except FileNotFoundError:
        return 127, f"{args[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{args[0]}: no answer within {timeout_s:g}s"
    return proc.returncode, (proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")).strip()


def valid_unit(name: str) -> bool:
    return bool(UNIT_NAME.match(name or ""))


def unit_name(name: str) -> str:
    return name if "." in name else f"{name}.service"


def _bytes(value: str) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return None if n >= 2**63 - 1 or n == 18446744073709551615 else n   # "infinity"


def unit_status(name: str, runner: Runner = run) -> dict[str, Any]:
    """`systemctl show` of one unit, in plain numbers. Never raises."""
    unit = unit_name(name)
    code, out = runner(["systemctl", "show", unit, "--no-pager", "-p", ",".join(UNIT_PROPS)], 10.0)
    props: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key] = value
    if code != 0 or props.get("LoadState") in (None, "not-found"):
        return {"unit": unit, "found": False, "active": None, "error": out[:200] if code else ""}
    gib = 1024 ** 3

    def gb(key: str) -> float | None:
        n = _bytes(props.get(key, ""))
        return None if n is None else round(n / gib, 2)
    return {
        "unit": unit, "found": True,
        "active": props.get("ActiveState"), "sub": props.get("SubState"),
        "result": props.get("Result"), "restarts": int(props.get("NRestarts") or 0),
        "started": props.get("ExecMainStartTimestamp") or props.get("ActiveEnterTimestamp") or None,
        "stopped": props.get("InactiveEnterTimestamp") or None,
        "exit_status": props.get("ExecMainStatus"),
        "main_pid": int(props.get("MainPID") or 0),
        "memory_gb": gb("MemoryCurrent"), "memory_high_gb": gb("MemoryHigh"),
        "memory_max_gb": gb("MemoryMax"), "swap_max_gb": gb("MemorySwapMax"),
        "swap_gb": gb("MemorySwapCurrent"), "cgroup": props.get("ControlGroup") or None,
        "enabled": props.get("UnitFileState"),
    }


def journal_tail(name: str, lines: int, runner: Runner = run, *, priority: str | None = None) -> list[str]:
    """The last `lines` journal lines of one unit (system journal), short-iso format."""
    lines = max(1, min(int(lines), 500))
    args = ["journalctl", "-u", unit_name(name), "-n", str(lines), "--no-pager", "-o", "short-iso", "-q"]
    if priority:
        args += ["-p", priority]
    code, out = runner(args, 15.0)
    if code != 0:
        return [f"(journal not readable: {out[:200]})"]
    return out.splitlines()[-lines:]


def http_json(url: str, timeout_s: float = 3.0, *, method: str = "GET", body: Any = None) -> Any:
    """GET/POST JSON. Raises OSError (URLError is one) or ValueError."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - configured local URL
        raw = resp.read(4 * 1024 * 1024)
    return json.loads(raw) if raw else {}


def comfy_queue(base_url: str, getter: Callable[[str], Any] = http_json) -> tuple[int, int] | None:
    """(running, pending), or None when the service does not answer."""
    try:
        body = getter(f"{base_url.rstrip('/')}/queue")
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    running, pending = body.get("queue_running"), body.get("queue_pending")
    if not isinstance(running, list) or not isinstance(pending, list):
        return None
    return len(running), len(pending)
