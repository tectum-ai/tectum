"""The GPU arbiter as pulse sees it: its ``GET /state`` and the busy answers modules
give while they wait for the model host.

The arbiter is being built alongside pulse, so everything here reads tolerantly: a
field that is missing or of the wrong type is left out, never an error.
"""

from __future__ import annotations

from typing import Any, Mapping

MAX_ROWS = 64


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def _text(value: Any, limit: int = 300) -> str:
    return str(value).strip()[:limit] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _first(item: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        if _text(item.get(key)):
            return _text(item.get(key))
    return ""


def _list(data: Any, *keys: str) -> list[dict[str, Any]]:
    for key in keys:
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)][:MAX_ROWS]
    return []


def _gb(item: Mapping[str, Any], stem: str) -> float | None:
    """A VRAM figure in GB, from ``<stem>_gb``, ``_mb``/``_mib`` or ``_bytes``."""
    for suffix, divide in (("_gb", 1.0), ("_mb", 1024.0), ("_mib", 1024.0), ("_bytes", float(2**30))):
        value = _number(item.get(stem + suffix))
        if value is not None and value >= 0:
            return value / divide
    return None


def eta_text(eta_s: Any) -> str:
    """Seconds -> 'about 3 min'. Empty when the arbiter gave no estimate."""
    seconds = _number(eta_s)
    if seconds is None or seconds < 0:
        return ""
    return f"about {max(1, round(seconds / 60))} min"


def is_busy(body: Any) -> bool:
    return isinstance(body, dict) and body.get("busy") is True


def busy_line(busy: Any, lead: str = "queued") -> str:
    """A busy answer in words: 'queued, #2 in line, about 3 min'."""
    busy = busy if isinstance(busy, dict) else {}
    parts = [lead] if lead else []
    position = _number(busy.get("position"))
    if position is not None and position >= 1:
        parts.append(f"#{int(position)} in line")
    if eta_text(busy.get("eta_s")):
        parts.append(eta_text(busy.get("eta_s")))
    return ", ".join(parts)


def busy_reason(busy: Any) -> str:
    """Why: the purpose of the work in the way, and who holds the model host."""
    busy = busy if isinstance(busy, dict) else {}
    purpose, holder = _text(busy.get("purpose")), _text(busy.get("holder"), 80)
    if purpose and holder:
        return f"{purpose} (held by {holder})"
    return purpose or (f"The model host is held by {holder}" if holder else _text(busy.get("message")))


def _work(row: Mapping[str, Any]) -> dict[str, Any]:
    position = _number(row.get("position"))
    return {
        "who": _first(row, "holder", "module", "name", "process", "kind"),
        "purpose": _first(row, "purpose", "description"),
        "run_id": _text(row.get("run_id"), 40),
        "card": _first(row, "card", "gpu"),
        "vram_gb": _gb(row, "vram") if _gb(row, "vram") is not None else _gb(row, "vram_used"),
        "eta": eta_text(row.get("eta_s")),
        "eta_s": _number(row.get("eta_s")),
        "position": int(position) if position is not None and position >= 1 else None,
        "since": row.get("since") or row.get("acquired_at") or row.get("started_at"),
    }


def _models(rows: Any) -> list[dict[str, Any]]:
    out = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, str) and row.strip():
            out.append({"name": row.strip()[:200], "vram_gb": None, "card": ""})
        elif isinstance(row, dict) and _first(row, "name", "model"):
            out.append({"name": _first(row, "name", "model"), "card": _first(row, "card", "gpu"),
                        "vram_gb": _gb(row, "vram") if _gb(row, "vram") is not None else _gb(row, "vram_used")})
    return out[:MAX_ROWS]


def view(state: Any) -> dict[str, Any]:
    """The arbiter's state in the shape the GPU page draws."""
    state = state if isinstance(state, dict) else {}
    loose = _models(state.get("models") or state.get("resident_models"))
    cards = []
    for number, row in enumerate(_list(state, "cards", "gpus")):
        index = _text(row.get("index"), 20) or str(number)
        name = _first(row, "name", "model") or f"GPU {index}"
        used, total = _gb(row, "vram_used"), _gb(row, "vram_total")
        if used is None and total is not None and _gb(row, "vram_free") is not None:
            used = max(0.0, total - _gb(row, "vram_free"))
        models = _models(row.get("models") or row.get("resident_models"))
        models += [m for m in loose if m["card"] and m["card"] in (index, name)]
        cards.append({"index": index, "name": name, "used_gb": used, "total_gb": total,
                      "share": (used / total if used is not None and total else None),
                      "models": models})
    placed = {id(m) for c in cards for m in c["models"]}
    holders = [_work(r) for r in _list(state, "holders", "leases")]
    external = [_work(r) for r in _list(state, "external", "external_work")]
    queue = sorted((_work(r) for r in _list(state, "queue", "waiting")),
                   key=lambda w: w["position"] if w["position"] is not None else 10**9)
    return {"cards": cards, "holders": holders, "external": external, "queue": queue,
            "unplaced_models": [m for m in loose if id(m) not in placed],
            "banner": banner(state, holders, external)}


def banner(state: Mapping[str, Any], holders: list[dict[str, Any]],
           external: list[dict[str, Any]]) -> str:
    """The site-wide line while work holds the model host; empty when it is free.

    The arbiter's own ``message`` is used as it is. ``busy`` decides when the arbiter
    sends it; otherwise any lease holder or external work counts.
    """
    flag = state.get("busy")
    busy = flag if isinstance(flag, bool) else bool(holders or external)
    if not busy:
        return ""
    if _text(state.get("message")):
        return _text(state.get("message"))
    first = (external + holders or [{}])[0]
    what = first.get("purpose") or first.get("who") or ""
    line = f"Model host busy: {what}" if what else "Model host busy"
    eta = first.get("eta") or eta_text(state.get("eta_s"))
    return f"{line}; back in {eta}." if eta else f"{line}."
