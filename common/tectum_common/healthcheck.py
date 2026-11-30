"""Container healthcheck command.

    python -m tectum_common.healthcheck --url http://127.0.0.1:4730/health
    python -m tectum_common.healthcheck --file /tmp/tectum-heartbeat      # portless worker

Exit 0 when healthy, 1 otherwise. A module that is degraded is healthy: /health
answers 200 and a worker keeps its heartbeat file fresh. Only a module that
cannot do its job at all (503, or `ok: false` in a worker) or a hung process
fails the check. Nothing restarts a container because of it.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_FILE = "/tmp/tectum-heartbeat"  # noqa: S108 - inside the container
DEFAULT_MAX_AGE_S = 45.0


def file_is_fresh(path: str, max_age_s: float, now: float | None = None) -> bool:
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return False
    return ((time.time() if now is None else now) - mtime) <= max_age_s


def url_is_ok(url: str, timeout_s: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 - loopback
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tectum_common.healthcheck")
    parser.add_argument("--url", help="GET this /health URL; healthy on HTTP 200")
    parser.add_argument("--file", help=f"heartbeat file of a portless worker (default {DEFAULT_FILE})")
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_S,
                        help="seconds a heartbeat file may go without an update")
    args = parser.parse_args(argv)
    if args.url:
        return 0 if url_is_ok(args.url) else 1
    path = args.file or os.environ.get("TECTUM_HEARTBEAT_FILE") or DEFAULT_FILE
    return 0 if file_is_fresh(path, args.max_age) else 1


if __name__ == "__main__":
    sys.exit(main())
