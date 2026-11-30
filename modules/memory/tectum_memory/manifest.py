"""The memory manifest."""

from __future__ import annotations

from tectum_common import Manifest

from . import MODULE, __version__
from .config import MemoryConfig

SCHEMA = "tectum_memory"
TOOLS = ("memory_store", "memory_recall", "memory_forget")


def build_manifest(port: int = 4740) -> Manifest:
    return Manifest(
        name=MODULE,
        version=__version__,
        port=port,
        capabilities=("cpu",),
        needs=("db",),
        tools=TOOLS,
        config_schema=MemoryConfig.model_json_schema(),
        schema=SCHEMA,
    )
