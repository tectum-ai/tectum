"""Entry point: `python -m tectum_gateway` serves; `python -m tectum_gateway fingerprint
https://host:port` prints the certificate fingerprint to pin (see docs/CONNECTORS.md)."""

from __future__ import annotations

import sys

import os

from tectum_common.app import serve
from tectum_common.settings import env_int
from tectum_common.settings import BadSetting, MissingSetting

from .app import EDGE_PORT, MANIFEST, create_gateway_app


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "fingerprint":
        from .connectors.tls import main as fingerprint
        return fingerprint(sys.argv[1:])
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        from .setupmode import main as setup
        return setup()
    try:
        app = create_gateway_app()
    except (MissingSetting, BadSetting) as exc:
        print(f"tectum-gateway: {exc}. Fix it in .env (./tectum init fills in what is missing).",
              file=sys.stderr)
        return 78  # EX_CONFIG
    try:
        edge_port = env_int("TECTUM_GATEWAY_EDGE_PORT", EDGE_PORT, os.environ)
    except RuntimeError as exc:
        print(f"tectum-gateway: {exc}.", file=sys.stderr)
        return 78
    # The LAN listener and the edge listener (the only one a tunnel may point at).
    serve(app, MANIFEST.port, extra=[(app.state.edge_app, edge_port)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
