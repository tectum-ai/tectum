"""Entry point: ``python -m tectum_reason api | worker | healthcheck api|worker``."""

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
        print(f"tectum-reason: {exc}. Run ./tectum init (see .env.example).", file=sys.stderr)
        raise SystemExit(78) from None  # EX_CONFIG


def run_api() -> None:
    from tectum_common.app import serve

    from .api import create_app

    env = _env_or_exit()
    serve(create_app(env), env.port)


async def _worker_main(env: Env) -> None:
    from tectum_common import run_worker
    from tectum_common.arbiter import ArbiterClient

    from .config import DEFAULTS, ConfigView
    from tectum_common.db import make_pool, quiet_pool_logging
    from .directory import ModelDirectory
    from .llm import ModelClient
    from .manifest import build_manifest
    from .peers import Peers
    from .worker import ALIVE_FILE, Worker

    holder: dict[str, Worker] = {}

    def health() -> dict:
        worker = holder.get("worker")
        return worker.health() if worker else {"ok": False, "degraded": ["db"], "role": "worker"}

    # A portless process: heartbeats with url null as a further instance of `reason`.
    async with run_worker(build_manifest(env.port), health=health, config_defaults=DEFAULTS,
                          migrations_dir=env.migrations_dir) as rt:
        quiet_pool_logging()
        config = ConfigView(rt.config)
        pool = make_pool(rt.db.connect_kwargs(), max_size=4, name="tectum-reason")
        await pool.open(wait=False)
        client = ModelClient(api_key=env.model_api_key)
        worker = holder["worker"] = Worker(
            pool, config, ModelDirectory(rt, config, client), client, Peers(rt, config),
            worker_id=f"{rt.instance}-{uuid.uuid4().hex[:8]}",
            migrated=lambda: rt.db.migrated, alive_file=ALIVE_FILE, arbiter=ArbiterClient(rt))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop.set)
        try:
            await worker.run_forever()
        finally:
            await client.aclose()
            with suppress(Exception):
                await asyncio.wait_for(pool.close(), timeout=3)


def healthcheck(target: str) -> int:
    if target == "worker":
        from .worker import ALIVE_FILE

        try:
            # The file is touched every loop turn; a long run renews through its lease task
            # only, so allow for the longest model call.
            return 0 if time.time() - ALIVE_FILE.stat().st_mtime < 3600 else 1
        except OSError:
            return 1
    import urllib.request

    port = os.environ.get("TECTUM_REASON_PORT", "4720")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            return 0 if resp.status == 200 else 1
    except Exception:
        return 1


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "api"
    if command == "api":
        run_api()
    elif command == "worker":
        asyncio.run(_worker_main(_env_or_exit()))
    elif command == "healthcheck":
        return healthcheck(argv[2] if len(argv) > 2 else "api")
    else:
        print("usage: python -m tectum_reason [api|worker|healthcheck api|worker]", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
