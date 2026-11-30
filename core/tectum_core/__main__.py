"""Entry point: `python -m tectum_core`."""

from __future__ import annotations

import sys

from tectum_common.app import serve
from tectum_common.settings import BadSetting, MissingSetting

from .app import MANIFEST, build_from_env


def main() -> int:
    try:
        app = build_from_env()
    except (MissingSetting, BadSetting) as exc:
        # Fail at boot with the variable named (and nothing else: no values).
        print(f"tectum-core: {exc}. Fix it in .env (./tectum init fills in what is missing).", file=sys.stderr)
        return 78  # EX_CONFIG
    serve(app, MANIFEST.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
