"""Entry point: ``python -m tectum_memory [serve|healthcheck]``."""

from __future__ import annotations

import os
import sys

from tectum_common.settings import MissingSetting

from .config import load_env


def healthcheck() -> int:
    import urllib.request

    port = os.environ.get("TECTUM_MEMORY_PORT", "4740")
    try:
        # 200 = ok or degraded; 503 (ok is false) raises and reports unhealthy.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            return 0 if resp.status == 200 else 1
    except Exception:
        return 1


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "serve"
    if command == "healthcheck":
        return healthcheck()
    if command != "serve":
        print("usage: python -m tectum_memory [serve|healthcheck]", file=sys.stderr)
        return 2
    try:
        env = load_env()
    except (MissingSetting, RuntimeError) as exc:
        # Fail at boot with the setting named (and no values).
        print(f"tectum-memory: {exc}. Set it in .env (see .env.example).", file=sys.stderr)
        return 78  # EX_CONFIG
    from tectum_common.app import serve

    from .api import create_app

    serve(create_app(env), env.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
