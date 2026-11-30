"""/setup: the first-run questions of `./tectum init` as one form.

Served only while Tectum is not configured (no tectum.yaml, or a secret compose needs is
missing or a placeholder); from then on every /setup path answers 404, exactly like a
path that does not exist. The answers go through `tectum_common.firstrun`, the code the
CLI runs: the same defaults, the same checks, the same two files. Secrets are made on
the server and never sent to the browser; the page says once how many were saved to .env.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from starlette.responses import RedirectResponse, Response

from tectum_common import firstrun as fr
from tectum_common import siteconfig as sc

from .guard import CODE_FIELD, SESSION_TTL_S, Access, SetupGuard
from .html import esc, hidden, not_found, notice, page, radio_field, read_form, select_field, text_field

COOKIE = "tectum_setup"
log = logging.getLogger("tectum.gateway.setup")

LAN_TEXT = (("none", "this host only (127.0.0.1)"),
            ("keyed", "every address; every call needs a key"),
            ("open", "every address; no key on the LAN (docs/LAN.md)"))


@dataclass(frozen=True)
class Site:
    """Where the checkout is, as this process sees it (the gateway mounts it at /site)."""

    root: Path

    @classmethod
    def from_env(cls, environ: dict[str, str] | os._Environ) -> "Site | None":
        root = (environ.get("TECTUM_SITE_DIR") or "").strip()
        return cls(Path(root)) if root else None

    @property
    def config_path(self) -> Path:
        return self.root / sc.CONFIG_FILE

    # secrets/ itself, not the checkout's .env symlink: the gateway is given config/ and
    # secrets/ read-write and the two example files read-only, never the whole checkout.
    @property
    def env_path(self) -> Path:
        return self.root / sc.SECRETS_DIR / sc.ENV_FILE

    @property
    def gateway_env_path(self) -> Path:
        return self.root / sc.SECRETS_DIR / ".env.gateway"

    def available(self) -> bool:
        return ((self.root / sc.EXAMPLE_FILE).is_file() and self.config_path.parent.is_dir()
                and self.env_path.parent.is_dir())

    def state(self) -> fr.State:
        return fr.state(self.config_path, self.env_path)


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = request.headers.get("host") or ""
    return origin in (f"http://{host}", f"https://{host}")


def _secure(request: Request) -> bool:
    return request.url.scheme == "https"


def _form_body(site: Site, values: dict[str, str], errors: dict[str, str], fresh: bool,
               csrf: str) -> str:
    rows = []
    for q in fr.QUESTIONS:
        if not fresh and not q.key.startswith("@"):
            continue
        value, error = values.get(q.key, ""), errors.get(q.key, "")
        if q.key == "@lan":
            rows.append(radio_field(q.key, "Reachable from other machines?", value, LAN_TEXT, error=error))
        elif q.key == "models.endpoints[0].kind":
            rows.append(select_field(q.key, "Model server kind", value, ("ollama", "openai"), error=error))
        elif q.key == "@start":
            rows.append(text_field(q.key, "Parts to start with docker compose up", value, error=error,
                                   help="Space separated, from: " + " ".join(fr.KNOWN_PARTS)
                                        + ". core always starts; add arbiter on the model host."))
        else:
            rows.append(text_field(q.key, q.text, value, error=error, help=f"{q.key}"
                                   + (f" (also {', '.join(q.also)})" if q.also else "")))
    general = errors.get("")
    kept = ("" if fresh else notice(
        f"<code>{esc(sc.CONFIG_FILE)}</code> exists and is kept, as <code>./tectum init</code> "
        "keeps it. Change its settings later on /settings or with <code>./tectum config set</code>. "
        "This form saves the parts to start, the network, and every missing secret."))
    return (
        "<h1>Set up Tectum</h1>"
        '<p class="lead">The same questions as <code>./tectum init</code>, each with its default '
        "filled in. Saving with nothing changed gives what <code>./tectum init --defaults</code> "
        "gives. Every setting can be changed later.</p>"
        + kept
        + (notice(esc(general), problem=True) if general else "")
        + (notice("Some answers need another look; nothing was saved.", problem=True) if errors else "")
        + '<form class="card" method="post" action="/setup">'
        + hidden("csrf", csrf) + "".join(rows)
        + '<p class="help">Secrets (a strong random value for every credential) are made on '
          "the server and saved to <code>.env</code> (mode 600). They are never shown here.</p>"
        + "<button type=\"submit\">Save and finish</button></form>")


def _unlock_body(error: str = "") -> str:
    return (
        "<h1>Set up Tectum</h1>"
        '<p class="lead">This page answers this host without a code. From anywhere else it '
        "needs the one-time setup code printed in the gateway's log:</p>"
        "<p><code>docker compose -f compose.setup.yaml logs gateway</code> (with "
        "<code>./tectum setup</code>), or <code>docker compose logs gateway</code>.</p>"
        + (notice(esc(error), problem=True) if error else "")
        + '<form class="card" method="post" action="/setup/unlock">'
        + text_field(CODE_FIELD, "Setup code", "", help="Like ABCD-EFGH-JKLM. Single use; "
                     "good for 30 minutes from when it was printed.")
        + "<button type=\"submit\">Continue</button></form>")


def _done_body(done: fr.Completed, site: Site, after: str) -> str:
    out = done.env
    made = len(out.generated) + len(out.replaced)
    secrets_line = (f"{made} secret(s) generated and saved to <code>.env</code> (mode 600)"
                    + (f", {len(out.kept)} kept" if out.kept else "")
                    + ". This is the only time this is said; no value is shown here or anywhere else.")
    return (
        "<h1>Tectum is set up</h1>"
        + notice(secrets_line)
        + '<section class="card"><ul>'
        + (f"<li><code>{esc(sc.CONFIG_FILE)}</code>: created.</li>" if done.config_written
           else f"<li><code>{esc(sc.CONFIG_FILE)}</code>: kept as it was.</li>")
        + f"<li>Starts: <code>{esc(', '.join(['core', *done.start]))}</code> "
          "(<code>COMPOSE_PROFILES</code> in <code>.env</code>).</li>"
        + f"<li>Network: <b>{esc(done.lan)}</b> (change it with <code>./tectum lan</code>).</li>"
        + "<li>Log in to pulse, and to /settings, with <code>TECTUM_GATEWAY_KEY</code> from "
          "<code>.env</code>.</li></ul></section>"
        + f"<p>{after}</p><p>This page is now locked: /setup answers 404.</p>")


def install(app: FastAPI, site: Site | None, guard: SetupGuard, *,
            on_done: Callable[[], None] | None = None,
            after_text: str = "Start it: <code>docker compose up -d</code> (the first start "
                              "builds the images, a few minutes).") -> None:
    lock = asyncio.Lock()

    def open_now() -> bool:
        return site is not None and site.available() and not site.state().configured

    def respond(request: Request, response: Response, acc: Access) -> Response:
        if acc.new_sid:
            response.set_cookie(COOKIE, acc.new_sid, max_age=SESSION_TTL_S, httponly=True,
                                samesite="strict", secure=_secure(request), path="/setup")
        return response

    def form_values(fresh_doc: sc.ConfigDoc) -> dict[str, str]:
        env = sc.EnvFile.read(site.env_path)
        start = [p for p in (env.get("COMPOSE_PROFILES") or "").split(",") if p and p != "core"] or None
        lan = fr.lan_name(env) if env.get("TECTUM_LAN") or env.get("TECTUM_BIND") else "none"
        return fr.defaults(fresh_doc, start, "none" if lan == "custom" else lan)

    def show_form(request: Request, acc: Access, values=None, errors=None, status_code=200) -> Response:
        doc, fresh = fr.setup_doc(site.root, site.config_path)
        values = values if values is not None else form_values(doc)
        body = _form_body(site, values, errors or {}, fresh, guard.sessions.csrf(acc.binding))
        return respond(request, page("Set up Tectum", body, status_code=status_code), acc)

    def caller(request: Request, form_code: str | None = None) -> Access | None:
        return guard.access(request.client.host if request.client else None, request.headers,
                            request.cookies.get(COOKIE), form_code)

    @app.get("/setup", include_in_schema=False)
    async def setup_page(request: Request) -> Response:
        if not open_now():
            return not_found()
        guard.ensure_code()
        acc = caller(request)
        if acc is None:
            return page("Set up Tectum", _unlock_body(), status_code=403)
        return show_form(request, acc)

    @app.post("/setup/unlock", include_in_schema=False)
    async def unlock(request: Request) -> Response:
        if not open_now():
            return not_found()
        guard.ensure_code()
        form = await read_form(request) or {}
        if guard.throttled():
            return page("Set up Tectum", _unlock_body("Too many wrong codes. Wait a minute."), status_code=429)
        sid = guard.redeem(form.get(CODE_FIELD))
        if sid is None:
            log.warning("setup code refused", extra={"client": request.client.host if request.client else ""})
            return page("Set up Tectum", _unlock_body(
                "That code is not right, has expired or was already used. A new one is in "
                "the log once the last one expires."), status_code=403)
        return respond(request, RedirectResponse("/setup", status_code=303), Access("session", "", sid))

    @app.post("/setup", include_in_schema=False)
    async def setup_submit(request: Request) -> Response:
        if not open_now():
            return not_found()
        guard.ensure_code()
        form = await read_form(request)
        if form is None:
            return page("Set up Tectum", notice("Send the form as application/x-www-form-urlencoded.",
                                                problem=True), status_code=415)
        acc = caller(request, form.get(CODE_FIELD))
        if acc is None:
            status = 429 if guard.throttled() else 403
            return page("Set up Tectum", _unlock_body("This needs the setup code."), status_code=status)
        if not acc.by_header and (not same_origin(request)
                                  or not guard.sessions.csrf_ok(acc.binding, form.get("csrf"))):
            return respond(request, page("Set up Tectum", notice(
                "The form had expired or came from another page. Load /setup again.", problem=True)
                + '<p><a href="/setup">Back to the form</a></p>', status_code=403), acc)
        answers = {q.key: form[q.key] for q in fr.QUESTIONS if q.key in form}
        async with lock:
            if not open_now():
                return not_found()
            try:
                done, refused = fr.complete(site.root, answers, config_path=site.config_path,
                                            env_path=site.env_path)
            except (fr.Refused, sc.ConfigError, OSError) as exc:
                log.error("setup could not write", extra={"error": str(exc)})
                return show_form(request, acc, {**form_values(fr.setup_doc(site.root, site.config_path)[0]),
                                                **answers},
                                 {"": f"Nothing could be saved: {exc}"}, status_code=500)
        if done is None:
            return show_form(request, acc, {**form_values(fr.setup_doc(site.root, site.config_path)[0]),
                                            **answers}, refused, status_code=400)
        log.info("setup finished", extra={"generated": len(done.env.generated) + len(done.env.replaced),
                                          "kept": len(done.env.kept), "start": done.start, "lan": done.lan})
        guard.sessions.close_all()
        if guard.code is not None:
            guard.code.used = True
        if on_done is not None:
            on_done()
        return respond(request, page("Tectum is set up", _done_body(done, site, after_text)), acc)

    @app.get("/setup/{rest:path}", include_in_schema=False)
    async def setup_other(rest: str) -> Response:
        return not_found()
