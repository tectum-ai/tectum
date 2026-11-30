"""The arbiter manifest."""

from __future__ import annotations

from tectum_common import Manifest

from . import MODULE, __version__
from .config import ArbiterConfig

TOOLS = ("arbiter_state", "arbiter_lease", "arbiter_renew", "arbiter_release")


def build_manifest(port: int = 4770) -> Manifest:
    # No database: leases live in memory and are short. A lease lost to a restart is
    # simply asked for again.
    return Manifest(name=MODULE, version=__version__, port=port, capabilities=("cpu",),
                    needs=(), tools=TOOLS, config_schema=ArbiterConfig.model_json_schema(),
                    schema=None)
