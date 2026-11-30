"""The fetch manifest, shared by the API and the worker processes."""

from __future__ import annotations

from tectum_common import Manifest

from . import MODULE, __version__
from .config import FetchConfig

SCHEMA = "tectum_fetch"
TOOLS = ("fetch_sources", "fetch_status")


def build_manifest(port: int = 4730) -> Manifest:
    return Manifest(
        name=MODULE,
        version=__version__,
        port=port,
        capabilities=("cpu",),
        needs=("db",),
        tools=TOOLS,
        config_schema=FetchConfig.model_json_schema(),
        schema=SCHEMA,
    )
