"""The Hosts page: a host agent's ``GET /status`` (deploy/host/) in the shape the page
draws, plus what the GPU arbiter knows about the same host (a failed image-service start,
a model loaded partly on the CPU).

Agents are separate programs, possibly older or newer than pulse, so everything is read
tolerantly: a field of the wrong type is dropped, never fatal to the page.
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import quote

UNIT = re.compile(r"^[A-Za-z0-9@_.:-]{1,128}$")
SEVERITIES = ("red", "amber")


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _str(value: Any, limit: int = 300) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def valid_unit(name: str) -> bool:
    return bool(UNIT.match(name or ""))


def unit_link(host: str, unit: str) -> str | None:
    return f"/hosts/{quote(host, safe='')}/unit/{quote(unit, safe='')}" if valid_unit(unit) else None


def _problem(host: str, raw: Mapping[str, Any]) -> dict[str, Any] | None:
    severity = raw.get("severity")
    title = _str(raw.get("title"), 160)
    if severity not in SEVERITIES or not title:
        return None
    unit = _str(raw.get("unit"), 128)
    return {"id": _str(raw.get("id"), 160), "severity": severity, "title": title,
            "detail": _str(raw.get("detail"), 400), "unit": unit or None, "link": unit_link(host, unit)}


def _arbiter_problems(host: str, state: Mapping[str, Any], comfy_unit: str) -> list[dict[str, Any]]:
    out = []
    comfy = _dict(state.get("comfyui"))
    failure = _dict(comfy.get("failure"))
    if comfy.get("state") == "failed" and failure:
        out.append({"id": "arbiter:comfyui", "severity": "red", "title": "ComfyUI did not come back after a pause",
                    "detail": f"{_str(failure.get('reason'))} (attempt {failure.get('attempts', '?')})",
                    "unit": comfy_unit, "link": unit_link(host, comfy_unit)})
    for split in _list(state.get("splits")):
        split = _dict(split)
        model = _str(split.get("model"), 120)
        if model:
            cpu, size = _num(split.get("cpu_gb")), _num(split.get("size_gb"))
            out.append({"id": f"split:{model}", "severity": "red",
                        "title": f"Model {model} runs partly on the CPU",
                        "detail": (f"{cpu:.1f} of {size:.1f} GB in system RAM" if cpu is not None and size
                                   else "part of it is in system RAM"),
                        "unit": "ollama.service", "link": unit_link(host, "ollama.service")})
    return out


def _actions(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    keep = ("comfyui_freed", "comfyui_stopped", "comfyui_start_requested", "comfyui_started",
            "comfyui_start_failed", "comfyui_stop_failed", "model_split_unloaded", "model_split",
            "model_split_unload_failed", "comfyui_freed_for_split", "comfyui_idle_released")
    out = []
    for a in _list(state.get("actions")):
        a = _dict(a)
        if a.get("action") in keep:
            out.append({"action": a["action"], "at": _str(a.get("at"), 40),
                        "text": ", ".join(f"{k}: {v}" for k, v in a.items()
                                          if k not in ("action", "at") and isinstance(v, (str, int, float))
                                          and not isinstance(v, bool))[:300]})
    return out[:10]


def endpoints_view(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The model pool as the Hosts page draws it: one row per model server, best first."""
    out = []
    for e in _list(_dict(data).get("endpoints")):
        e = _dict(e)
        name = _str(e.get("name"), 64)
        if not name:
            continue
        healthy = e.get("healthy")
        out.append({"name": name, "kind": _str(e.get("kind"), 16), "url": _str(e.get("url"), 200),
                    "priority": e.get("priority") if isinstance(e.get("priority"), int) else 0,
                    "state": "up" if healthy is True else ("down" if healthy is False else "unknown"),
                    "version": _str(e.get("version"), 40), "error": _str(e.get("error"), 200),
                    "models": e.get("models") if isinstance(e.get("models"), int) else None,
                    "card_gb": _num(e.get("gpu_card_gb")) or _num(e.get("gpu_total_gb")),
                    "arbiter": e.get("arbiter") is True})
    return out


def view(name: str, status: Mapping[str, Any], arbiter: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What the Hosts page draws for one host."""
    mem = _dict(status.get("memory"))
    load = _dict(status.get("load"))
    comfy = _dict(status.get("comfyui"))
    comfy_unit_raw = _dict(comfy.get("unit"))
    comfy_unit = _str(comfy_unit_raw.get("unit"), 128) or "comfyui.service"

    problems = [p for p in (_problem(name, _dict(r)) for r in _list(status.get("problems"))) if p]
    if arbiter:
        seen = {p["id"] for p in problems}
        problems += [p for p in _arbiter_problems(name, arbiter, comfy_unit) if p["id"] not in seen]
    problems.sort(key=lambda p: SEVERITIES.index(p["severity"]))

    cards = []
    for c in _list(_dict(status.get("gpus")).get("cards")):
        c = _dict(c)
        total, used = _num(c.get("total_gb")), _num(c.get("used_gb"))
        procs = []
        for p in _list(c.get("processes")):
            p = _dict(p)
            unit = _str(p.get("unit"), 128)
            procs.append({"pid": p.get("pid") if isinstance(p.get("pid"), int) else None,
                          "name": _str(p.get("name"), 120).rsplit("/", 1)[-1] or "?",
                          "path": _str(p.get("name"), 200), "used_gb": _num(p.get("used_gb")),
                          "unit": unit or None, "link": unit_link(name, unit) if unit.endswith(".service") else None})
        cards.append({"index": c.get("index") if isinstance(c.get("index"), int) else None,
                      "name": _str(c.get("name"), 80) or "GPU", "total_gb": total, "used_gb": used,
                      "share": (used / total) if total and used is not None else None, "processes": procs})

    models = []
    for m in _list(_dict(status.get("ollama")).get("models")):
        m = _dict(m)
        if _str(m.get("name")):
            models.append({"name": _str(m.get("name"), 120), "size_gb": _num(m.get("size_gb")),
                           "vram_gb": _num(m.get("vram_gb")), "cpu_gb": _num(m.get("cpu_gb")),
                           "split": m.get("split") is True, "expires_at": _str(m.get("expires_at"), 60)})

    nics = []
    for n in _list(status.get("nics")):
        n = _dict(n)
        if _str(n.get("name")):
            nics.append({"name": _str(n.get("name"), 32), "state": _str(n.get("state"), 16),
                         "carrier": n.get("carrier") is True, "wireless": n.get("wireless") is True,
                         "speed": n.get("speed_mbps") if isinstance(n.get("speed_mbps"), int) else None,
                         "addresses": [_str(a, 64) for a in _list(n.get("addresses")) if isinstance(a, str)],
                         "default_route": n.get("default_route") is True,
                         "subnet_route": n.get("subnet_route") is True, "watched": n.get("watched") is True})

    units = []
    for u in _list(status.get("units")):
        u = _dict(u)
        unit = _str(u.get("unit"), 128)
        if unit and u.get("found"):
            units.append({"unit": unit, "active": _str(u.get("active"), 20), "sub": _str(u.get("sub"), 20),
                          "restarts": u.get("restarts") if isinstance(u.get("restarts"), int) else None,
                          "started": _str(u.get("started"), 60), "memory_gb": _num(u.get("memory_gb")),
                          "memory_max_gb": _num(u.get("memory_max_gb")), "link": unit_link(name, unit)})

    wd = _dict(status.get("watchdog"))
    watchdog = None
    if wd.get("installed"):
        modes = _dict(wd.get("modes"))
        watchdog = {"state": _str(wd.get("state"), 20) or ("error" if wd.get("error") else "unknown"),
                    "iface": _str(wd.get("iface"), 32), "failures": wd.get("failures") if isinstance(wd.get("failures"), int) else 0,
                    "steps": [s for s in _list(wd.get("steps_this_incident")) if isinstance(s, str)],
                    "actions": _str(modes.get("actions"), 10), "reboot": _str(modes.get("reboot"), 10),
                    "age_s": _num(wd.get("age_s")), "stale": wd.get("stale") is True,
                    "incidents": len(_list(wd.get("incidents")))}

    arb_comfy = _dict((arbiter or {}).get("comfyui"))
    return {
        "name": name, "host": _str(status.get("host"), 64), "version": _str(status.get("version"), 20),
        "uptime_s": _num(status.get("uptime_s")),
        "problems": problems, "red": any(p["severity"] == "red" for p in problems),
        "memory": {"total": _num(mem.get("total_gb")), "used": _num(mem.get("used_gb")),
                   "available": _num(mem.get("available_gb")), "swap_total": _num(mem.get("swap_total_gb")),
                   "swap_used": _num(mem.get("swap_used_gb"))},
        "load": {"1m": _num(load.get("1m")), "5m": _num(load.get("5m")), "15m": _num(load.get("15m")),
                 "cpus": load.get("cpus") if isinstance(load.get("cpus"), int) else None},
        "cards": cards, "gpus_error": _str(_dict(status.get("gpus")).get("error"), 200),
        "models": models, "nics": nics, "units": units, "watchdog": watchdog,
        "comfy": {"unit": comfy_unit, "active": _str(comfy_unit_raw.get("active"), 20),
                  "reachable": comfy.get("reachable") is True, "healthy": comfy.get("healthy") is True,
                  "running": comfy.get("running") if isinstance(comfy.get("running"), int) else None,
                  "pending": comfy.get("pending") if isinstance(comfy.get("pending"), int) else None,
                  "torch_gb": _num(comfy.get("torch_vram_gb")),
                  "arbiter_state": _str(arb_comfy.get("state"), 20),
                  "link": unit_link(name, comfy_unit)},
        "actions": _actions(arbiter or {}),
    }


def unit_view(host: str, unit: str, data: Mapping[str, Any], arbiter: Mapping[str, Any] | None) -> dict[str, Any]:
    """The diagnostics page for one unit: state, last restart, last error lines, the
    journal tail, and the arbiter's record of a failed start when the unit is the image
    service."""
    st = _dict(data.get("status"))
    lines = lambda key: [_str(l, 600) for l in _list(data.get(key)) if isinstance(l, str)][-500:]  # noqa: E731
    failure = None
    comfy = _dict((arbiter or {}).get("comfyui"))
    for key in ("failure", "last_failure"):
        f = _dict(comfy.get(key))
        if f and ("comfy" in unit.lower()):
            failure = {"current": key == "failure", "at": _str(f.get("at"), 40), "reason": _str(f.get("reason")),
                       "attempts": f.get("attempts") if isinstance(f.get("attempts"), int) else None,
                       "retry_at": _str(f.get("retry_at"), 40),
                       "journal": [_str(l, 600) for l in _list(f.get("journal")) if isinstance(l, str)]}
            break
    return {"host": host, "unit": unit,
            "found": st.get("found") is True, "active": _str(st.get("active"), 20), "sub": _str(st.get("sub"), 20),
            "result": _str(st.get("result"), 40), "restarts": st.get("restarts") if isinstance(st.get("restarts"), int) else None,
            "started": _str(st.get("started"), 60), "stopped": _str(st.get("stopped"), 60),
            "exit_status": _str(st.get("exit_status"), 20), "memory_gb": _num(st.get("memory_gb")),
            "memory_max_gb": _num(st.get("memory_max_gb")),
            "errors": lines("errors"), "journal": lines("journal"), "failure": failure}
