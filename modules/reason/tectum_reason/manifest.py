"""The reason manifest, shared by the API and the worker processes."""

from __future__ import annotations

from tectum_common import Manifest

from . import MODULE, __version__
from .config import ReasonConfig

SCHEMA = "tectum_reason"
TOOLS = ("reason_ask", "reason_status", "reason_runs", "reason_divergence", "reason_model_drift")


def build_manifest(port: int = 4720) -> Manifest:
    return Manifest(
        name=MODULE,
        version=__version__,
        port=port,
        capabilities=("cpu", "gpu"),   # the API needs none; reason-worker runs the models
        needs=("db", "fetch", "memory"),
        tools=TOOLS,
        config_schema=ReasonConfig.model_json_schema(),
        schema=SCHEMA,
    )
