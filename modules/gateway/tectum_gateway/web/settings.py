"""/settings: change tectum.yaml, and rotate secrets, from a browser.

Behind the gateway's own credential, and stricter than a tool call: only the master key
(TECTUM_GATEWAY_KEY), in either LAN mode, since this page can change everything. A
browser logs in once with it (an HttpOnly, SameSite=Strict session cookie, 8 hours); a
script sends it as `Authorization: Bearer`. Served on the LAN listener only, never on
the edge listener.

Writing is the CLI's: `firstrun.change_settings` (the checks of `./tectum config set`)
then `siteconfig.write`, which is round-trip, so comments, order and hand edits survive;
only the settings whose value was changed on the form are written. If the file changed
since the form was loaded, nothing is written and the form is shown again with the new
values. Secrets can be rotated (`siteconfig.rotate_secret`, as `./tectum secrets
rotate`), never viewed.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable

from fastapi import FastAPI, Request
from starlette.responses import RedirectResponse, Response

from tectum_common import firstrun as fr
from tectum_common import siteconfig as sc

from .guard import Sessions, Throttle
from .html import esc, hidden, notice, page, read_form, select_field, text_field
from .setup import Site, same_origin

COOKIE = "tectum_settings"
SESSION_HOURS = 8
LOGIN_ATTEMPTS_PER_MINUTE = 10
log = logging.getLogger("tectum.gateway.settings")


def file_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def install(app: FastAPI, site: Site | None, is_master: Callable[[str | None], bool]) -> None:
    sessions = Sessions(SESSION_HOURS * 3600)
    throttle = Throttle(LOGIN_ATTEMPTS_PER_MINUTE)

    def bearer(request: Request) -> str | None:
        scheme, _, cred = (request.headers.get("authorization") or "").partition(" ")
        return cred.strip() if scheme.lower() == "bearer" and cred.strip() else None

    def who(request: Request) -> tuple[str, bool] | None:
        """(CSRF binding, came with a bearer key) for an allowed caller, else None."""
        key = bearer(request)
        if key is not None:
            return ("bearer", True) if is_master(key) else None
        sid = request.cookies.get(COOKIE)
        return (f"s:{sid}", False) if sessions.valid(sid) else None

    def login_page(problem: str = "", status_code: int = 200) -> Response:
        body = ("<h1>Settings</h1>"
                '<p class="lead">Log in with the gateway\'s master key, '
                "<code>TECTUM_GATEWAY_KEY</code> from <code>.env</code>. Scoped keys cannot "
                "change settings.</p>"
                + (notice(esc(problem), problem=True) if problem else "")
                + '<form class="card" method="post" action="/settings/login">'
                + text_field("key", "Master key", "", kind="password", autocomplete="current-password")
                + "<button type=\"submit\">Log in</button></form>")
        return page("Tectum settings", body, status_code=status_code)

    def unavailable() -> Response:
        return page("Tectum settings", "<h1>Settings</h1>" + notice(
            "This gateway cannot see the checkout, so it cannot change settings here. "
            "<code>compose.yaml</code> mounts <code>config/</code> and <code>secrets/</code> under "
            "<code>/site</code> (run <code>./tectum init</code> once if <code>secrets/</code> is missing); "
            "or use <code>./tectum config set</code>.", problem=True), status_code=503)

    def writable() -> bool:
        return os.access(site.config_path.parent, os.W_OK) and os.access(site.env_path.parent, os.W_OK)

    def settings_page(binding: str, *, values: dict[str, str] | None = None,
                      errors: dict[str, str] | None = None, message: str = "", problem: bool = False,
                      status_code: int = 200) -> Response:
        try:
            text = site.config_path.read_text(encoding="utf-8")
            doc = sc.parse(text, site.config_path)
        except (OSError, sc.ConfigError) as exc:
            return page("Tectum settings", "<h1>Settings</h1>" + notice(
                f"{esc(sc.CONFIG_FILE)} cannot be read: {esc(exc)}", problem=True), status_code=500)
        current = {q.key: fr.shown(sc.get_value(doc, sc.split_key(q.key), None))
                   for q in fr.SETTING_QUESTIONS}
        values = {**current, **(values or {})}
        errors = errors or {}
        csrf = sessions.csrf(binding)
        fields = []
        for q in fr.SETTING_QUESTIONS:
            if q.key == "models.endpoints[0].kind":
                fields.append(select_field(q.key, "Model server kind", values[q.key], ("ollama", "openai"),
                                           error=errors.get(q.key, "")))
            else:
                fields.append(text_field(q.key, q.text, values[q.key], error=errors.get(q.key, ""),
                                         help=q.key + (f" (also {', '.join(q.also)})" if q.also else "")))
        problems = sc.validate(doc)
        check = (notice(f"{len(sc.errors(problems))} error(s), "
                        f"{len(problems) - len(sc.errors(problems))} warning(s) in the file now: "
                        "<code>./tectum config check</code> lists them.", problem=bool(sc.errors(problems)))
                 if problems else "")
        read_only = "" if writable() else notice(
            "The gateway may not write the checkout, so saving will fail. Record the owner with "
            "<code>./tectum init</code> (it adds <code>TECTUM_UID</code> and <code>TECTUM_GID</code> "
            "to .env), then <code>docker compose up -d gateway</code>.", problem=True)
        try:
            env = sc.EnvFile.read(site.env_path)
            gw_env = sc.EnvFile.read(site.gateway_env_path)
            names = sc.rotatable(env, gw_env)
        except (OSError, sc.ConfigError):
            names = []
        rotate_rows = "".join(
            f'<tr><td><code>{esc(n)}</code></td><td><form method="post" action="/settings/rotate">'
            f'{hidden("csrf", csrf)}{hidden("name", n)}'
            f'<button class="quiet" type="submit">Rotate</button></form></td></tr>' for n in names)
        body = (
            '<h1>Settings</h1><p class="lead">Changes are written to '
            f"<code>{esc(sc.CONFIG_FILE)}</code> the way <code>./tectum config set</code> writes "
            "them: comments, order and anything edited by hand are kept, and only what you change "
            "here is different. Core picks changes up without a restart.</p>"
            + (notice(message, problem=problem) if message else "") + read_only + check
            + '<form class="card" method="post" action="/settings">'
            + hidden("csrf", csrf) + hidden("base", file_hash(text)) + "".join(fields)
            + "<h2>Any other setting</h2>"
            + text_field("other_key", "Setting", values.get("other_key", ""), error=errors.get("other_key", ""),
                         help="Dotted, as in ./tectum config set: reason.grounding, "
                              "models.endpoints[1].url, ...")
            + text_field("other_value", "Value", values.get("other_value", ""),
                         help="Read as YAML: 12, 0.8, true, [a, b], {k: v}. Text settings stay text.")
            + '<button type="submit">Save</button></form>'
            + '<h2>Secrets</h2><section class="card"><p class="help">Rotating gives a secret a new '
              "random value in <code>.env</code> (scoped client keys: <code>.env.gateway</code>); "
              "the previous file is kept as <code>.prev</code>. No value is ever shown. The page "
              "then says what to restart.</p>"
            + (f"<table>{rotate_rows}</table>" if rotate_rows else "<p>No secrets found.</p>")
            + "</section>"
            + f'<form method="post" action="/settings/logout">{hidden("csrf", csrf)}'
              '<button class="quiet" type="submit">Log out</button></form>')
        return page("Tectum settings", body, status_code=status_code)

    def guarded(request: Request, form: dict[str, str] | None) -> tuple[str, bool] | Response:
        if site is None or not site.available():
            return unavailable()
        caller = who(request)
        if caller is None:
            if bearer(request) is not None:
                return page("Tectum settings", notice("Only the master key may change settings.",
                                                      problem=True), status_code=403)
            return RedirectResponse("/settings", status_code=303) if form is not None else login_page()
        binding, by_bearer = caller
        if form is not None and not by_bearer and (
                not same_origin(request) or not sessions.csrf_ok(binding, form.get("csrf"))):
            return page("Tectum settings", notice("The form had expired or came from another page. "
                                                  '<a href="/settings">Load it again</a>.', problem=True),
                        status_code=403)
        return caller

    @app.get("/settings", include_in_schema=False)
    async def settings_get(request: Request) -> Response:
        caller = guarded(request, None)
        if isinstance(caller, Response):
            return caller
        return settings_page(caller[0])

    @app.post("/settings/login", include_in_schema=False)
    async def login(request: Request) -> Response:
        if site is None or not site.available():
            return unavailable()
        client = request.client.host if request.client else ""
        if throttle.blocked(client):
            return login_page("Too many attempts. Wait a minute and try again.", 429)
        form = await read_form(request) or {}
        if not same_origin(request):
            return login_page("The form came from another page.", 403)
        if not is_master(form.get("key")):
            throttle.hit(client)
            log.warning("settings login refused", extra={"client": client})
            return login_page("That is not the master key.", 401)
        sid = sessions.open()
        response = RedirectResponse("/settings", status_code=303)
        response.set_cookie(COOKIE, sid, max_age=SESSION_HOURS * 3600, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/settings")
        return response

    @app.post("/settings/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        form = await read_form(request) or {}
        caller = guarded(request, form)
        if isinstance(caller, Response):
            return caller
        sessions.close(request.cookies.get(COOKIE))
        response = RedirectResponse("/settings", status_code=303)
        response.delete_cookie(COOKIE, path="/settings")
        return response

    @app.post("/settings", include_in_schema=False)
    async def settings_post(request: Request) -> Response:
        form = await read_form(request)
        if form is None:
            return page("Tectum settings", notice("Send the form as application/x-www-form-urlencoded.",
                                                  problem=True), status_code=415)
        caller = guarded(request, form)
        if isinstance(caller, Response):
            return caller
        binding = caller[0]
        try:
            text = site.config_path.read_text(encoding="utf-8")
            doc = sc.parse(text, site.config_path)
        except (OSError, sc.ConfigError) as exc:
            return settings_page(binding, message=f"{esc(sc.CONFIG_FILE)} cannot be read: {esc(exc)}",
                                 problem=True, status_code=500)
        if form.get("base") and form["base"] != file_hash(text):
            return settings_page(binding, status_code=409, problem=True, message=(
                f"{esc(sc.CONFIG_FILE)} changed since this page was loaded (by hand, or another "
                "save). Nothing was written; the form now shows the file as it is."))
        changes: list[tuple[list[str | int], object]] = []
        errors: dict[str, str] = {}
        for q in fr.SETTING_QUESTIONS:
            if q.key not in form:
                continue
            raw = form[q.key].strip()
            parts = sc.split_key(q.key)
            if raw == fr.shown(sc.get_value(doc, parts, None)):
                continue          # unchanged: not written, so it keeps its exact form in the file
            value = ([x.strip() for x in raw.replace(",", " ").split() if x.strip()] if q.as_list
                     else sc.parse_value(raw, parts))
            for key in (q.key, *q.also):
                changes.append((sc.split_key(key), value))
        other = form.get("other_key", "").strip()
        if other:
            try:
                parts = sc.split_key(other)
                changes.append((parts, sc.parse_value(form.get("other_value", ""), parts)))
            except ValueError as exc:
                errors["other_key"] = str(exc)
        if errors:
            return settings_page(binding, values=form, errors=errors, status_code=400, problem=True,
                                 message="Nothing was saved.")
        if not changes:
            return settings_page(binding, message="Nothing changed, so nothing was written.")
        try:
            done = fr.change_settings(doc, changes)
        except fr.Refused as exc:
            return settings_page(binding, values=form, status_code=400, problem=True,
                                 message=f"Nothing was saved. {esc(exc)}")
        try:
            sc.write(doc, site.config_path)
        except OSError as exc:
            log.error("settings could not be written", extra={"error": type(exc).__name__})
            return settings_page(binding, values=form, status_code=500, problem=True, message=(
                f"Nothing was saved: the gateway may not write {esc(sc.CONFIG_FILE)} "
                f"({esc(type(exc).__name__)}). See the note above."))
        log.info("settings saved", extra={"keys": [k for k, _, _ in done]})
        listed = "".join(f"<li><code>{esc(k)}</code>: {esc(fr.shown(o) if o is not None else '(not set)')}"
                         f" &rarr; {esc(fr.shown(n))}</li>" for k, o, n in done)
        return settings_page(binding, message=f"Saved. Core picks it up without a restart.<ul>{listed}</ul>")

    @app.post("/settings/rotate", include_in_schema=False)
    async def rotate(request: Request) -> Response:
        form = await read_form(request) or {}
        caller = guarded(request, form)
        if isinstance(caller, Response):
            return caller
        binding = caller[0]
        name = form.get("name", "")
        path = site.gateway_env_path if name.startswith("GATEWAY_KEY_") else site.env_path
        try:
            env = sc.EnvFile.read(path)
            steps = sc.rotate_secret(env, name)
        except sc.RotateRefused as exc:
            return settings_page(binding, message=f"Not rotated: {esc(exc)}", problem=True, status_code=400)
        except (OSError, sc.ConfigError) as exc:
            log.error("rotation could not be written", extra={"error": type(exc).__name__})
            return settings_page(binding, status_code=500, problem=True, message=(
                f"Not rotated: {esc(path.name)} could not be written ({esc(type(exc).__name__)})."))
        log.info("secret rotated", extra={"secret": name})
        steps_html = "".join(f"<li><code>{esc(s)}</code></li>" if s.startswith("docker") else f"<li>{esc(s)}</li>"
                             for s in steps)
        return settings_page(binding, message=(
            f"<code>{esc(name)}</code>: a new value was saved to <code>{esc(path.name)}</code>; the "
            f"previous file is <code>{esc(path.name)}.prev</code>. The value is not shown. Then, in "
            f"this order:<ol>{steps_html}</ol>"))
