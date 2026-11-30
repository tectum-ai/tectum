"""The pulse web UI (port 4760): server-rendered pages over core's and the modules' APIs.

Every page needs a session. Every state-changing request needs the session's CSRF
token. Every panel is built from a ``Result`` and shows itself as unavailable, with
the reason, when its backing service cannot be reached; the rest of the page renders.
Text from backends (model answers, memory entries, claims) is always escaped.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import ChainableUndefined, Environment, FileSystemLoader, select_autoescape
from tectum_common import Manifest, create_module_app

from . import MODULE, __version__, charts, forms, gpu, hosts
from .backends import Backends, Result
from .config import DEFAULTS, ConfigView, Env, PulseConfig
from .security import PRE_COOKIE, PRE_TTL_S, SESSION_COOKIE, Session, Sessions, Throttle, same_origin

log = logging.getLogger("tectum.pulse.app")

HERE = Path(__file__).resolve().parent
WINDOWS = {"15m": 900, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
GROUPINGS = {"target,tool": "target and tool", "target": "target", "caller": "caller",
             "target,caller": "target and caller", "tool": "tool"}
NAV = (("status", "Status"), ("calls", "Calls"), ("reason", "Reason"), ("memory", "Memory"),
       ("queue", "Queue"), ("gpu", "GPU"), ("hosts", "Hosts"), ("config", "Config"))
MESSAGES = {
    "deleted": ("ok", "Memory entry deleted."),
    "delete_failed": ("bad", "The entry could not be deleted."),
    "read_only": ("bad", "This key is read-only: a scoped key cannot change anything here."),
    "bad_request": ("bad", "That request was not accepted (stale or missing form token). Try again."),
    "logged_out": ("ok", "You are logged out."),
    "asked": ("ok", "Question queued. A run takes minutes: this page fills in as it goes."),
}
SECURITY_HEADERS = {
    # Nothing is loaded from anywhere but this server: no CDN, no fonts, no inline script.
    "Content-Security-Policy": ("default-src 'none'; style-src 'self'; script-src 'self'; "
                                "img-src 'self'; connect-src 'self'; form-action 'self'; "
                                "base-uri 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def build_manifest(port: int = 4760) -> Manifest:
    return Manifest(name=MODULE, version=__version__, port=port, capabilities=("cpu",),
                    needs=("core", "gateway"), tools=(),
                    config_schema=PulseConfig.model_json_schema(), schema=None)


def _ago(value: Any) -> str:
    """Seconds, an epoch or an ISO time -> '3 min ago'."""
    try:
        if isinstance(value, str):
            seconds = time.time() - datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        elif isinstance(value, (int, float)) and value > 1e9:
            seconds = time.time() - float(value)
        else:
            seconds = float(value)
    except (TypeError, ValueError):
        return "unknown"
    seconds = max(0.0, seconds)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return f"{seconds / size:.0f} {unit} ago"
    return f"{seconds:.0f} s ago"


def _when(value: Any) -> str:
    try:
        stamp = (datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str)
                 else datetime.fromtimestamp(float(value), tz=timezone.utc))
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, AttributeError, OverflowError, OSError):
        return ""


def _num(value: Any, digits: int = 0) -> str:
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def _pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "-"


def _endpoints(service: Mapping[str, Any]) -> list[dict[str, str]]:
    """The non-HTTP endpoints an instance declares in ``manifest.endpoints`` (a syslog
    listener on UDP, say). The field is free-form: an entry that is not an object, or
    that says nothing, is skipped."""
    manifest = service.get("manifest")
    declared = manifest.get("endpoints") if isinstance(manifest, dict) else None
    found: list[dict[str, str]] = []
    for item in declared if isinstance(declared, list) else []:
        if not isinstance(item, dict):
            continue
        protocol = str(item.get("protocol") or item.get("proto") or item.get("kind") or "")
        if protocol_is_http(protocol):
            continue
        address = str(item.get("address") or item.get("url") or "")
        port, published = item.get("port"), item.get("published_port")
        if port not in (None, "") and not address.endswith(f":{port}"):
            address = f"{address}:{port}" if address else f"port {port}"
        if published not in (None, "", port):
            address += f" (published as {published})"
        entry = {"name": str(item.get("name") or ""), "protocol": protocol, "address": address,
                 "note": str(item.get("description") or item.get("note") or "")}
        entry = {k: v[:200] for k, v in entry.items()}
        if any(entry.values()) and entry not in found:
            found.append(entry)
        if len(found) >= 20:
            break
    return found


def protocol_is_http(protocol: str) -> bool:
    return protocol.strip().lower() in ("http", "https")


def _seen(service: Mapping[str, Any]) -> float:
    value = service.get("last_seen")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    """``data[key]`` as a list of objects, whatever the backend actually sent."""
    value = data.get(key) if isinstance(data, dict) else None
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _counts_text(counts: list[int]) -> str:
    """[1, 3, 5] -> "1, 3 or 5"."""
    words = [str(c) for c in counts]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]


def _picker_view(data: Any, chosen: list[str] | None = None,
                 synthesis: str | None = None) -> dict[str, Any]:
    """reason's /models/picker made safe to draw, whatever it sent. ``chosen`` and
    ``synthesis`` replace the defaults (a form sent back with a problem)."""
    rows = []
    for r in _rows(data, "models"):
        name = r.get("model")
        if not isinstance(name, str) or not name or name in {x["model"] for x in rows}:
            continue
        size = r.get("size_gb")
        rows.append({
            "model": name, "missing": r.get("missing") is True,
            "size_gb": size if isinstance(size, (int, float)) and not isinstance(size, bool) else None,
            "fits_one_gpu": r.get("fits_one_gpu") if isinstance(r.get("fits_one_gpu"), bool) else None,
            "over_cap": r.get("over_cap") is not None and r.get("over_cap") is not False,
            "configured": r.get("configured") is True,
            "checked": (name in chosen) if chosen is not None else r.get("selected") is True,
        })
    for r in rows:
        r["checked"] = r["checked"] and not r["missing"]
    raw_counts = data.get("counts") if isinstance(data, dict) else None
    counts = sorted({c for c in raw_counts if isinstance(c, int) and not isinstance(c, bool) and c > 0}
                    ) if isinstance(raw_counts, list) else []
    counts = counts or [1, 3, 5]
    count = data.get("count") if isinstance(data, dict) else None
    default_synth = data.get("synthesis") if isinstance(data, dict) else None
    notes = data.get("notes") if isinstance(data, dict) else None
    return {
        "rows": rows, "names": [r["model"] for r in rows if not r["missing"]],
        "synthesis": synthesis if synthesis is not None
        else (default_synth if isinstance(default_synth, str) else ""),
        "counts": counts, "counts_text": _counts_text(counts),
        "count": count if count in counts else counts[len(counts) // 2],
        "notes": [n for n in notes if isinstance(n, str)][:6] if isinstance(notes, list) else [],
        "card_gb": data.get("gpu_card_gb") if isinstance(data, dict)
        and isinstance(data.get("gpu_card_gb"), (int, float)) else None,
    }


def _int(value: str | None, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value))) if value not in (None, "") else default
    except ValueError:
        return default


def create_app(env: Env, *, environ: Mapping[str, str] | None = None,
               http_client: httpx.AsyncClient | None = None, heartbeat: bool = True) -> FastAPI:
    app = create_module_app(build_manifest(env.port), config_defaults=DEFAULTS,
                            heartbeat=heartbeat, http_client=http_client, environ=environ)
    rt = app.state.tectum
    config = ConfigView(rt.config)
    backends = Backends(rt, config)
    sessions = Sessions(rt._secret)
    throttle = Throttle()
    app.state.sessions, app.state.backends = sessions, backends

    # ChainableUndefined: a field a backend left out renders as nothing, it does not raise.
    templates = Environment(loader=FileSystemLoader(HERE / "templates"), undefined=ChainableUndefined,
                            autoescape=select_autoescape(default=True, default_for_string=True))
    templates.filters.update(ago=_ago, when=_when, num=_num, pct=_pct,
                             busy_line=gpu.busy_line, busy_reason=gpu.busy_reason)
    templates.globals.update(bar=charts.bar, sim_class=charts.sim_class)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def harden(request: Request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ── helpers ──────────────────────────────────────────────────────────────

    # Open LAN (docs/LAN.md): every visitor is an admin; no login, no key. CSRF tokens are
    # still required on every change, bound to this one shared session.
    lan_session = Session(sid="lan", role="admin", exp=float("inf")) if rt.lan_open else None

    def session_of(request: Request) -> Session | None:
        return sessions.read(request.cookies.get(SESSION_COOKIE)) or lan_session

    def to_login(request: Request) -> RedirectResponse:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)

    def secure_cookie(request: Request) -> bool:
        mode = config().cookie_secure
        return mode == "always" or (mode == "auto" and request.url.scheme == "https")

    async def page(request: Request, template: str, session: Session | None = None,
                   status_code: int = 200, refresh: int = 0, **context: Any) -> HTMLResponse:
        host_busy = ""
        if session is not None:   # the banner: only while an arbiter is registered and reports work
            arbiter = await backends.arbiter_state()
            host_busy = gpu.view(arbiter.data)["banner"] if arbiter.ok else ""
        shared = dict(nav=NAV, version=__version__, session=session,
                      notice=MESSAGES.get(request.query_params.get("msg", "")),
                      csrf=sessions.csrf_token(session.sid) if session else "",
                      path=request.url.path, refresh=refresh, host_busy=host_busy)
        try:
            html = templates.get_template(template).render(**shared, **context)
        except Exception as exc:  # noqa: BLE001 - a reply in a shape the page cannot draw
            log.error("page could not be drawn", extra={"page": template, "reason": type(exc).__name__})
            html = templates.get_template("broken.html").render(**shared)
            status_code = 502
        return HTMLResponse(html, status_code=status_code)

    def csrf_valid(request: Request, binding: str | None, token: str | None) -> bool:
        return (same_origin(request.headers.get("origin"), request.headers.get("host"))
                and sessions.csrf_ok(binding, token))

    # ── login / logout ───────────────────────────────────────────────────────

    async def login_page(request: Request, problem: str = "", status_code: int = 200) -> HTMLResponse:
        cookie, nonce = sessions.issue_pre()
        next_path = request.query_params.get("next", "")
        response = await page(request, "login.html", status_code=status_code, problem=problem,
                        login_csrf=sessions.csrf_token(f"pre:{nonce}"), next_path=next_path)
        response.set_cookie(PRE_COOKIE, cookie, max_age=PRE_TTL_S, httponly=True,
                            samesite="strict", secure=secure_cookie(request), path="/login")
        return response

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if session_of(request):
            return RedirectResponse("/status", status_code=303)
        return await login_page(request)

    @app.post("/login")
    async def login(request: Request):
        form = await request.form()
        nonce = sessions.read_pre(request.cookies.get(PRE_COOKIE))
        if not csrf_valid(request, f"pre:{nonce}" if nonce else None, str(form.get("csrf", ""))):
            return await login_page(request, "The login form had expired. Please try again.", 400)
        client = request.client.host if request.client else "unknown"
        if not throttle.allow(client, config().login_attempts_per_minute):
            return await login_page(request, "Too many attempts. Wait a minute and try again.", 429)
        key = str(form.get("key", "")).strip()
        if not key or len(key) > 512:
            return await login_page(request, "Enter a key.", 400)
        role, problem = await backends.check_key(key)
        if role is None:
            log.warning("login refused", extra={"client": client, "reason": problem})
            return await login_page(request, problem[:1].upper() + problem[1:] + ".", 401)
        cookie, session = sessions.issue(role, config().session_hours)
        log.info("login", extra={"client": client, "role": role})
        next_path = str(form.get("next", ""))
        if not next_path.startswith("/") or next_path.startswith("//") or "\\" in next_path:
            next_path = "/status"   # only ever redirect within this site
        response = RedirectResponse(next_path, status_code=303)
        response.set_cookie(SESSION_COOKIE, cookie, max_age=int(config().session_hours * 3600),
                            httponly=True, samesite="strict", secure=secure_cookie(request), path="/")
        response.delete_cookie(PRE_COOKIE, path="/login")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        session = session_of(request)
        form = await request.form()
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not csrf_valid(request, session.sid, str(form.get("csrf", ""))):
            return RedirectResponse("/status?msg=bad_request", status_code=303)
        sessions.revoke(session)
        response = RedirectResponse("/login?msg=logged_out", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/")
    async def root(request: Request):
        return RedirectResponse("/status" if session_of(request) else "/login", status_code=303)

    # ── 1. status ────────────────────────────────────────────────────────────

    @app.get("/status", response_class=HTMLResponse)
    async def status_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        registry = await backends.registry(fresh=True)
        modules: dict[str, list[dict[str, Any]]] = {}
        endpoints: list[dict[str, str]] = []
        for service in _rows(registry.data, "services") if registry.ok else []:
            if not isinstance(service.get("health"), dict):
                service["health"] = {}
            service["status"] = str(service.get("status") or "down")
            modules.setdefault(str(service.get("name")), []).append(service)
        counts = {"up": 0, "degraded": 0, "unhealthy": 0, "down": 0, "replaced": 0}
        for name, instances in modules.items():
            # A restarted container registers under a new instance name and the old one
            # stays listed as down until core forgets it. That is not an outage: when a
            # live instance has taken its place (same address, seen later), say so.
            live = [s for s in instances if s["status"] != "down"]
            for service in instances:
                if service["status"] == "down" and any(
                        other.get("url") == service.get("url")
                        and _seen(other) >= _seen(service) for other in live):
                    service["status"] = "replaced"
                counts[service["status"]] = counts.get(service["status"], 0) + 1
                if service["status"] != "replaced":
                    endpoints += [{"module": name, "instance": str(service.get("instance")),
                                   "status": service["status"], **e} for e in _endpoints(service)]
            instances.sort(key=lambda s: (s["status"] == "replaced", s["status"] == "down", -_seen(s)))
        # Replaced instances pile up across restarts and bury the live ones: hidden unless
        # asked for. A query parameter, so the choice survives the page's auto-refresh.
        show_replaced = request.query_params.get("replaced") == "show"
        if not show_replaced:
            modules = {name: shown for name, instances in modules.items()
                       if (shown := [s for s in instances if s["status"] != "replaced"])}
        return await page(request, "status.html", session, registry=registry, refresh=config().refresh_s,
                    modules=dict(sorted(modules.items())), counts=counts, endpoints=endpoints,
                    show_replaced=show_replaced,
                    persisted=registry.data.get("persisted") if registry.ok else None)

    # ── 2. calls ─────────────────────────────────────────────────────────────

    @app.get("/calls", response_class=HTMLResponse)
    async def calls_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        q = request.query_params
        window = q.get("window") if q.get("window") in WINDOWS else "1h"
        group = q.get("group") if q.get("group") in GROUPINGS else "target,tool"
        filters = {k: q.get(k, "")[:80] for k in ("target", "tool", "caller")}
        ok = q.get("ok") if q.get("ok") in ("true", "false") else ""
        common = {"window_s": WINDOWS[window], **filters}
        summary = await backends.core("/call-log/summary", {**common, "group_by": group})
        recent = await backends.core("/call-log", {**common, "ok": ok, "limit": config().page_size,
                                                   "before": q.get("before", "")[:200]})
        groups = _rows(summary.data, "groups") if summary.ok else []
        for g in groups:
            if not isinstance(g.get("latency_ms"), dict):
                g["latency_ms"] = {}
        top = max((g.get("calls") or 0 for g in groups), default=0)
        slowest = max((g["latency_ms"].get("p95") or 0 for g in groups), default=0)
        base = {"window": window, "group": group, **filters, "ok": ok}
        return await page(request, "calls.html", session, summary=summary, recent=recent, groups=groups,
                    top=top, slowest=slowest, window=window, windows=list(WINDOWS), group=group,
                    groupings=GROUPINGS, group_cols=group.split(","), filters=filters, ok=ok,
                    next_query=urlencode({**base, "before": recent.data.get("next")})
                    if recent.ok and recent.data.get("next") else "")

    # ── 3. reason ────────────────────────────────────────────────────────────

    async def render_reason(request: Request, session: Session, ask: dict[str, Any] | None = None,
                            status_code: int = 200) -> HTMLResponse:
        q = request.query_params
        size = config().page_size
        offset = _int(q.get("offset"), 0, 0, 1_000_000)
        state = q.get("state") if q.get("state") in ("queued", "running", "done", "failed") else ""
        model, topic = q.get("model", "")[:200], q.get("topic", "")[:120]
        runs = await backends.module("reason", "/runs", {"limit": size, "offset": offset,
                                                        "state": state})
        drift = await backends.module("reason", "/drift", {"model": model, "topic": topic,
                                                          "limit": 400})
        picker = await backends.module("reason", "/models/picker")
        chooser = _picker_view(picker.data if picker.ok else None,
                               (ask or {}).get("models"), (ask or {}).get("synthesis"))
        history = [h for h in _rows(drift.data, "history") if h.get("model")] if drift.ok else []
        return await page(request, "reason.html", session, runs=runs, drift=drift, state=state,
                    model=model, topic=topic, offset=offset, size=size,
                    picker=picker, chooser=chooser, ask=ask or {}, status_code=status_code,
                    chart=charts.drift_chart(history),
                    models=list(dict.fromkeys(str(h["model"]) for h in history)),
                    topics=sorted({str(h.get("topic") or "") for h in history} - {""}))

    @app.get("/reason", response_class=HTMLResponse)
    async def reason_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        return await render_reason(request, session)

    @app.post("/reason/ask")
    async def reason_ask(request: Request):
        """Ask reason a question with the contributors and synthesis model picked on the
        page. The pick is checked against the models reason says the host has."""
        session = session_of(request)
        if session is None:
            return to_login(request)
        form = await request.form()
        if not csrf_valid(request, session.sid, str(form.get("csrf", ""))):
            return RedirectResponse("/reason?msg=bad_request", status_code=303)
        if not session.can_write:
            return RedirectResponse("/reason?msg=read_only", status_code=303)
        question = str(form.get("question", "")).strip()[:2000]
        chosen = list(dict.fromkeys(str(m)[:200] for m in form.getlist("model")))[:20]
        synthesis = str(form.get("synthesis_model", ""))[:200]
        ask = {"question": question, "models": chosen, "synthesis": synthesis}
        picker = await backends.module("reason", "/models/picker")
        view = _picker_view(picker.data if picker.ok else None)
        problem = ""
        unknown = [m for m in chosen if m not in view["names"]]
        if not question:
            problem = "Ask a question first."
        elif not picker.ok:
            problem = "The model list is unavailable, so the pick cannot be checked. Try again shortly."
        elif unknown:
            problem = "; ".join(f"{m} is not on the model host" for m in unknown[:3]) + "."
        elif len(chosen) not in view["counts"]:
            problem = (f"Pick {view['counts_text']} contributors; {len(chosen)} were picked. "
                       "An odd number lets a vote break a tie.")
        elif synthesis not in view["names"]:
            problem = "Pick the synthesis model from the list."
        if problem:
            return await render_reason(request, session, {**ask, "problem": problem}, status_code=400)
        result = await backends.module("reason", "/ask", method="POST", json_body={
            "question": question, "models": chosen, "synthesis_model": synthesis})
        run_id = result.data.get("run_id") if result.ok else None
        log.info("reason ask", extra={"ok": result.ok, "run_id": run_id, "models": chosen,
                                      "synthesis": synthesis})
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            why = result.error or "reason sent no run id"
            return await render_reason(request, session,
                                       {**ask, "problem": f"reason did not take the question: {why}"},
                                       status_code=502)
        return RedirectResponse(f"/reason/runs/{run_id}?msg=asked", status_code=303)

    @app.get("/reason/runs/{run_id}", response_class=HTMLResponse)
    async def reason_run_page(request: Request, run_id: int):
        session = session_of(request)
        if session is None:
            return to_login(request)
        report = await backends.module("reason", f"/runs/{run_id}/divergence")
        matrix: dict[str, dict[str, float]] = {}
        models: list[str] = []
        if report.ok:
            models = [str(a["model"]) for a in _rows(report.data, "answers") if a.get("ok") and a.get("model")]
            for cell in _rows(report.data, "similarities"):
                a, b, value = cell.get("model_a"), cell.get("model_b"), cell.get("similarity")
                if a is None or b is None or not isinstance(value, (int, float)):
                    continue
                matrix.setdefault(str(a), {})[str(b)] = value
                matrix.setdefault(str(b), {})[str(a)] = value
        return await page(request, "reason_run.html", session, report=report, run_id=run_id,
                    matrix=matrix, models=models,
                    labels=("consensus", "majority", "contested", "solo"),
                    status_code=404 if report.status == 404 else 200)

    # ── 4. memory ────────────────────────────────────────────────────────────

    @app.get("/memory", response_class=HTMLResponse)
    async def memory_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        q = request.query_params
        size = config().page_size
        offset = _int(q.get("offset"), 0, 0, 1_000_000)
        search = q.get("q", "")[:300]
        intent = q.get("intent") if q.get("intent") in (
            "news", "reference", "direct", "logs", "network") else ""
        expired = q.get("expired") == "1"
        entries = await backends.module("memory", "/memory", {
            "q": search, "intent": intent, "limit": size, "offset": offset,
            "include_expired": "true" if expired else ""})
        return await page(request, "memory.html", session, entries=entries, search=search,
                    intent=intent, expired=expired, offset=offset, size=size,
                    query=urlencode({"q": search, "intent": intent, "expired": "1" if expired else ""}))

    @app.get("/memory/{entry_id}", response_class=HTMLResponse)
    async def memory_entry_page(request: Request, entry_id: int):
        session = session_of(request)
        if session is None:
            return to_login(request)
        entry = await backends.module("memory", f"/memory/{entry_id}")
        sources: Result | None = None
        provenance = entry.data.get("provenance") if entry.ok else None
        provenance = provenance if isinstance(provenance, dict) else {}
        request_id = provenance.get("fetch_request_id")
        if isinstance(request_id, int) and not isinstance(request_id, bool) and request_id > 0:
            sources = await backends.module("fetch", f"/fetch/{request_id}/documents")
        ids = provenance.get("fetch_document_ids")
        wanted = {i for i in ids if isinstance(i, int)} if isinstance(ids, list) else set()
        return await page(request, "memory_entry.html", session, entry=entry, entry_id=entry_id,
                    sources=sources, wanted=wanted,
                    status_code=404 if entry.status == 404 else 200)

    @app.post("/memory/{entry_id}/delete")
    async def memory_delete(request: Request, entry_id: int):
        session = session_of(request)
        if session is None:
            return to_login(request)
        form = await request.form()
        if not csrf_valid(request, session.sid, str(form.get("csrf", ""))):
            return RedirectResponse(f"/memory/{entry_id}?msg=bad_request", status_code=303)
        if not session.can_write:
            return RedirectResponse(f"/memory/{entry_id}?msg=read_only", status_code=303)
        result = await backends.module("memory", f"/memory/{entry_id}", method="DELETE")
        log.info("memory entry delete", extra={"entry_id": entry_id, "ok": result.ok})
        if not result.ok:
            return RedirectResponse(f"/memory/{entry_id}?msg=delete_failed", status_code=303)
        return RedirectResponse("/memory?msg=deleted", status_code=303)

    # ── 5. queue ─────────────────────────────────────────────────────────────

    @app.get("/queue", response_class=HTMLResponse)
    async def queue_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        # Job counts live in core.jobs, which only core may read. Core has no API for
        # them yet; when it gains GET /jobs/summary this page fills in by itself.
        summary = await backends.core("/jobs/summary")
        if summary.status == 404:
            summary = Result.fail("core has no job-count API yet (GET /jobs/summary)", 404)
        rows = [r for r in _rows(summary.data, "counts")
                if isinstance(r.get("count"), int)] if summary.ok else []
        waiting_gpu = sum(r["count"] for r in rows
                          if r.get("capability") == "gpu" and r.get("state") == "queued")
        kinds: dict[tuple[str, str], dict[str, int]] = {}
        for r in rows:
            kinds.setdefault((str(r.get("kind")), str(r.get("capability"))), {})[str(r.get("state"))] = r["count"]
        return await page(request, "queue.html", session, summary=summary, kinds=dict(sorted(kinds.items())),
                    waiting_gpu=waiting_gpu, states=("queued", "running", "done", "failed", "dead"))

    # ── 6. gpu ───────────────────────────────────────────────────────────────

    @app.get("/gpu", response_class=HTMLResponse)
    async def gpu_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        state = await backends.arbiter_state(fresh=True)
        return await page(request, "gpu.html", session, state=state, refresh=10,
                          gpu=gpu.view(state.data) if state.ok else None)

    # ── 6b. hosts ────────────────────────────────────────────────────────────

    def host_entry(name: str):
        return next((h for h in config().hosts if h.name == name), None)

    async def arbiter_for(entry) -> dict[str, Any] | None:
        if not entry.arbiter:
            return None
        state = await backends.arbiter_state(fresh=True)
        return state.data if state.ok else None

    @app.get("/hosts", response_class=HTMLResponse)
    async def hosts_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        shown = []
        for entry in config().hosts:
            got = await backends.host_agent(entry.url, "/status")
            shown.append({"name": entry.name, "result": got,
                          "view": hosts.view(entry.name, got.data, await arbiter_for(entry)) if got.ok else None})
        pool = await backends.model_endpoints()
        return await page(request, "hosts.html", session, hosts=shown, refresh=15, pool=pool,
                          endpoints=hosts.endpoints_view(pool.data) if pool.ok else [])

    @app.get("/hosts/{name}/unit/{unit}", response_class=HTMLResponse)
    async def host_unit_page(request: Request, name: str, unit: str):
        session = session_of(request)
        if session is None:
            return to_login(request)
        entry = host_entry(name)
        if entry is None or not hosts.valid_unit(unit):
            return await page(request, "host_unit.html", session, status_code=404, missing=True,
                              host=name[:64], unit=unit[:128], result=None, diag=None)
        got = await backends.host_agent(entry.url, "/unit", {"name": unit, "n": 100})
        diag = hosts.unit_view(entry.name, unit, got.data if got.ok else {}, await arbiter_for(entry))
        return await page(request, "host_unit.html", session, missing=False, host=entry.name, unit=unit,
                          result=got, diag=diag)

    # ── 7. config ────────────────────────────────────────────────────────────

    async def schemas() -> dict[str, dict[str, Any]]:
        registry = await backends.registry()
        out: dict[str, dict[str, Any]] = {}
        if registry.ok:
            for service in _rows(registry.data, "services"):
                manifest = service.get("manifest")
                schema = manifest.get("config_schema") if isinstance(manifest, dict) else None
                if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
                    out.setdefault(str(service.get("name")), schema)
        return out

    @app.get("/config", response_class=HTMLResponse)
    async def config_page(request: Request):
        session = session_of(request)
        if session is None:
            return to_login(request)
        listing = await backends.core("/config")
        sections = []
        if listing.ok:
            names = listing.data.get("sections")
            for name in [n for n in names if isinstance(n, str)][:40] if isinstance(names, list) else []:
                got = await backends.core(f"/config/{name}")
                sections.append({"name": name, "result": got,
                                 "yaml": forms.as_yaml(name, got.data.get("config")) if got.ok else "",
                                 "unresolved": got.data.get("unresolved", []) if got.ok else []})
        known = await schemas()
        present = {s["name"] for s in sections}
        return await page(request, "config.html", session, listing=listing, sections=sections,
                    forms_for=sorted(known), absent=sorted(set(known) - present))

    @app.get("/config/{section}", response_class=HTMLResponse)
    async def config_section_page(request: Request, section: str):
        session = session_of(request)
        if session is None:
            return to_login(request)
        section = section[:40]
        current = await backends.core(f"/config/{section}")
        schema = (await schemas()).get(section)
        fields = forms.build_fields(schema, current.data.get("config") if current.ok else None) if schema else []
        changes: dict[str, Any] = {}
        problems: list[str] = []
        snippet = ""
        if schema and request.query_params.get("make") == "1":
            changes, problems = forms.read_form(fields, request.query_params)
            if not problems:
                snippet = forms.snippet(section, current.data.get("config") if current.ok else None, changes)
        return await page(request, "config_section.html", session, section=section, current=current,
                    schema=schema, fields=fields, changes=changes, problems=problems,
                    snippet=snippet, made=request.query_params.get("make") == "1",
                    current_yaml=forms.as_yaml(section, current.data.get("config")) if current.ok else "")

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    return app
