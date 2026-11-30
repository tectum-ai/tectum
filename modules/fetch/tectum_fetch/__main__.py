"""Entry point: ``python -m tectum_fetch api | worker | healthcheck api|worker``."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
import uuid
from contextlib import suppress

from tectum_common.settings import MissingSetting

from .config import Env, load_env


def _env_or_exit() -> Env:
    try:
        return load_env()
    except (MissingSetting, RuntimeError) as exc:
        # Fail at boot with the setting named (and no values).
        print(f"tectum-fetch: {exc}. Set it in .env (see .env.example).", file=sys.stderr)
        raise SystemExit(78) from None  # EX_CONFIG


def run_api() -> None:
    from tectum_common.app import serve

    from .api import create_app

    env = _env_or_exit()
    serve(create_app(env), env.port)


async def _worker_main(env: Env) -> None:
    from tectum_common import run_worker

    from .config import DEFAULTS, ConfigView
    from tectum_common.db import make_pool, quiet_pool_logging
    from .manifest import build_manifest
    from .net import HttpFetcher
    from .ratelimit import DbHostGate
    from .worker import ALIVE_FILE, Worker

    holder: dict[str, Worker] = {}

    def health() -> dict:
        worker = holder.get("worker")
        return worker.health() if worker else {"ok": False, "degraded": ["db"], "role": "worker"}

    # run_worker gives a portless process the same runtime as the API: heartbeat with
    # url null (a further instance of `fetch` in the registry), config from core,
    # tokens, and this module's migrations applied at boot.
    async with run_worker(
        build_manifest(env.port),
        health=health,
        config_defaults=DEFAULTS,
        migrations_dir=env.migrations_dir,
    ) as rt:
        quiet_pool_logging()
        config = ConfigView(rt.config)
        pool = make_pool(rt.db.connect_kwargs(), max_size=config().worker_concurrency + 3, name="tectum-fetch")
        await pool.open(wait=False)
        fetcher = HttpFetcher(config, DbHostGate(pool, config))
        worker = holder["worker"] = Worker(
            pool,
            config,
            fetcher,
            worker_id=f"{rt.instance}-{uuid.uuid4().hex[:8]}",
            alive_file=ALIVE_FILE,
            migrated=lambda: rt.db.migrated,
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop.set)
        try:
            await worker.run_forever()
        finally:
            await fetcher.aclose()
            with suppress(Exception):
                await asyncio.wait_for(pool.close(), timeout=3)


def run_worker_process() -> None:
    env = _env_or_exit()
    asyncio.run(_worker_main(env))


def healthcheck(target: str) -> int:
    if target == "worker":
        from .worker import ALIVE_FILE

        try:
            return 0 if time.time() - ALIVE_FILE.stat().st_mtime < 90 else 1
        except OSError:
            return 1
    import urllib.request

    port = os.environ.get("TECTUM_FETCH_PORT", "4730")
    try:
        # 200 = ok or degraded; 503 (ok is false) raises and reports unhealthy.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            return 0 if resp.status == 200 else 1
    except Exception:
        return 1


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "api"
    if command == "api":
        run_api()
    elif command == "worker":
        run_worker_process()
    elif command == "healthcheck":
        return healthcheck(argv[2] if len(argv) > 2 else "api")
    else:
        print("usage: python -m tectum_fetch [api|worker|healthcheck api|worker]", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
