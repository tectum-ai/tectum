"""HTML for /setup and /settings: one stylesheet inline, no script, no external asset."""

from __future__ import annotations

import html
from collections.abc import Iterable
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

MAX_FORM_BYTES = 64 * 1024

# No script at all; inline styles only; forms post only here; never framed.
CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}

STYLE = """
:root{color-scheme:light dark;--fg:#1d2125;--bg:#fafafa;--muted:#5b636b;--line:#d5d9dd;
--card:#fff;--accent:#2f6f4f;--bad:#a32a2a;--note:#eef5f0}
@media (prefers-color-scheme:dark){:root{--fg:#e6e8ea;--bg:#16191c;--muted:#9aa3ab;
--line:#33393f;--card:#1e2226;--accent:#7cc39a;--bad:#f08a8a;--note:#1f2d25}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,sans-serif;color:var(--fg);
background:var(--bg)}main{max-width:46rem;margin:2rem auto;padding:0 1rem}
h1{font-size:1.4rem;margin:0 0 .25rem}h2{font-size:1.1rem;margin:1.75rem 0 .5rem}
p.lead{color:var(--muted);margin-top:0}form.card,section.card{background:var(--card);
border:1px solid var(--line);border-radius:8px;padding:1rem 1.25rem;margin:1rem 0}
label{display:block;font-weight:600;margin:.9rem 0 .2rem}
.help{color:var(--muted);font-size:.85rem;margin:.1rem 0 .3rem;font-weight:400}
input[type=text],input[type=password],select{width:100%;padding:.45rem .55rem;font:inherit;
color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:6px}
input:focus,select:focus{outline:2px solid var(--accent);outline-offset:1px}
fieldset{border:0;padding:0;margin:0}.radio{display:flex;gap:.5rem;align-items:baseline;
font-weight:400;margin:.25rem 0}button{font:inherit;padding:.5rem 1rem;border-radius:6px;
border:1px solid var(--accent);background:var(--accent);color:var(--bg);cursor:pointer;
margin-top:1.1rem}button.quiet{background:transparent;color:var(--accent);margin-top:0;
padding:.25rem .7rem}.error{color:var(--bad);font-size:.9rem;margin:.2rem 0}
.notice{background:var(--note);border:1px solid var(--accent);border-radius:8px;
padding:.75rem 1rem;margin:1rem 0}.problem{border-color:var(--bad)}
code{font-family:ui-monospace,monospace;font-size:.9em}
table{border-collapse:collapse;width:100%}td{padding:.35rem 0;border-bottom:1px solid var(--line)}
td:last-child{text-align:right}ol{padding-left:1.25rem}
"""


def esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def page(title: str, body: str, *, status_code: int = 200,
         headers: dict[str, str] | None = None) -> HTMLResponse:
    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width, initial-scale=1">'
           f'<meta name="robots" content="noindex"><title>{esc(title)}</title>'
           f'<style>{STYLE}</style></head><body><main>{body}</main></body></html>')
    return HTMLResponse(doc, status_code=status_code, headers={**HEADERS, **(headers or {})})


def not_found() -> JSONResponse:
    """What any unknown path answers, so a locked /setup looks like no /setup at all."""
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def notice(text: str, *, problem: bool = False) -> str:
    return f'<div class="notice{" problem" if problem else ""}" role="status">{text}</div>'


def hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def text_field(name: str, label: str, value: str, *, help: str = "", error: str = "",
               kind: str = "text", autocomplete: str = "off") -> str:
    fid = "f-" + "".join(c if c.isalnum() else "-" for c in name)
    return (f'<label for="{fid}">{esc(label)}</label>'
            + (f'<p class="help">{esc(help)}</p>' if help else "")
            + f'<input type="{kind}" id="{fid}" name="{esc(name)}" value="{esc(value)}" '
              f'autocomplete="{autocomplete}" spellcheck="false">'
            + (f'<p class="error">{esc(error)}</p>' if error else ""))


def select_field(name: str, label: str, value: str, options: Iterable[str], *, error: str = "") -> str:
    fid = "f-" + "".join(c if c.isalnum() else "-" for c in name)
    opts = "".join(f'<option value="{esc(o)}"{" selected" if o == value else ""}>{esc(o)}</option>'
                   for o in options)
    return (f'<label for="{fid}">{esc(label)}</label><select id="{fid}" name="{esc(name)}">{opts}</select>'
            + (f'<p class="error">{esc(error)}</p>' if error else ""))


def radio_field(name: str, label: str, value: str, options: Iterable[tuple[str, str]], *,
                error: str = "") -> str:
    items = "".join(
        f'<label class="radio"><input type="radio" name="{esc(name)}" value="{esc(v)}"'
        f'{" checked" if v == value else ""}> <span><b>{esc(v)}</b>: {esc(text)}</span></label>'
        for v, text in options)
    return (f'<fieldset><legend><label>{esc(label)}</label></legend>{items}</fieldset>'
            + (f'<p class="error">{esc(error)}</p>' if error else ""))


async def read_form(request: Request) -> dict[str, str] | None:
    """An urlencoded form body, at most MAX_FORM_BYTES; None when it is not one. A name
    given more than once keeps its last value."""
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype not in ("application/x-www-form-urlencoded", ""):
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    try:
        return dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=False))
    except (UnicodeDecodeError, ValueError):
        return None
