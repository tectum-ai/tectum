"""`python -m tectum_gateway setup`: the gateway as the first-run wizard.

Run before Tectum has any secret, so it needs none: no core, no database, no module
secret. It serves /setup (and /health) on 4710 until the form is saved, then exits 0 so
that `./tectum setup` can start the stack. Started by `./tectum setup` through
compose.setup.yaml, which mounts the checkout at /site.

If Tectum is already configured it says so and exits 0 at once: /setup is locked.

Settings (environment):
  TECTUM_SITE_DIR       the checkout, as this container sees it (default /site)
  TECTUM_SETUP_BIND     the address the port is published on, on the host (default
                        127.0.0.1). Only while it is a loopback address is the docker host
                        itself (this container's default gateway) treated as "this host",
                        able to set up without the code.
  TECTUM_SETUP_STAY=1   keep serving after setup (/setup then answers 404).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Mapping

from fastapi import FastAPI
from starlette.responses import JSONResponse

from . import __version__
from .web import setup as web_setup
from .web.guard import SetupGuard, docker_host_address, is_loopback

PORT = 4710
EXIT_AFTER_S = 3.0
log = logging.getLogger("tectum.gateway.setup")


def announce_code(code: str, ttl_s: float) -> None:
    """The one place the setup code is shown: the gateway's own log (stderr)."""
    minutes = int(ttl_s // 60)
    print(f"tectum-gateway: setup code {code} (single use, good for {minutes} minutes). "
          f"Enter it on /setup from another machine; this host needs no code.",
          file=sys.stderr, flush=True)


def trusted_peers(environ: Mapping[str, str]) -> list[str]:
    bind = (environ.get("TECTUM_SETUP_BIND") or "127.0.0.1").strip()
    if bind != "localhost" and not is_loopback(bind):
        return []
    host = docker_host_address()
    return [host] if host else []


def create_setup_app(environ: Mapping[str, str] | None = None, *, guard: SetupGuard | None = None,
                     on_done=None) -> FastAPI:
    env = os.environ if environ is None else environ
    site = web_setup.Site.from_env({"TECTUM_SITE_DIR": env.get("TECTUM_SITE_DIR") or "/site"})
    app = FastAPI(title="tectum-gateway setup", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url=None)
    guard = guard or SetupGuard(trusted=trusted_peers(env), announce=announce_code)
    app.state.guard, app.state.site = guard, site

    @app.get("/health")
    async def health():
        configured = site.state().configured if site.available() else False
        return JSONResponse({"ok": True, "mode": "setup", "configured": configured,
                             "degraded": [] if site.available() else ["site"]})

    web_setup.install(app, site, guard, on_done=on_done, after_text=(
        "If you started this with <code>./tectum setup</code>, the stack starts now (the first "
        "start builds the images, a few minutes). Otherwise: <code>docker compose up -d</code>."))
    return app


def main(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    site = web_setup.Site.from_env({"TECTUM_SITE_DIR": env.get("TECTUM_SITE_DIR") or "/site"})
    if not site.available():
        print(f"tectum-gateway: {site.root} is not a Tectum checkout (no tectum.example.yaml); "
              "mount it there (compose.setup.yaml does)", file=sys.stderr)
        return 78
    if site.state().configured:
        print("tectum-gateway: Tectum is already configured; /setup is locked. Change settings "
              "on /settings, or with ./tectum config set.", file=sys.stderr, flush=True)
        return 0

    import uvicorn

    server: uvicorn.Server | None = None

    def finished() -> None:
        if env.get("TECTUM_SETUP_STAY") == "1":
            return
        print("tectum-gateway: setup is saved; stopping the setup page.", file=sys.stderr, flush=True)

        def stop() -> None:
            if server is not None:
                server.should_exit = True
        threading.Timer(EXIT_AFTER_S, stop).start()

    app = create_setup_app(env, on_done=finished)
    print("tectum-gateway: Tectum is not configured yet. Open http://127.0.0.1:4710/setup on "
          "this host.", file=sys.stderr, flush=True)
    app.state.guard.issue()
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_config=None,  # noqa: S104
                                           access_log=False, timeout_graceful_shutdown=5))
    server.run()
    return 0
