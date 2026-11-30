"""The sense manifest."""

from __future__ import annotations

from tectum_common import Manifest

from . import MODULE, __version__
from .config import SenseConfig

SCHEMA = "tectum_sense"
TOOLS = ("sense_recent", "sense_search", "sense_stats")


def build_manifest(port: int = 4750, syslog_port: int = 5140,
                   syslog_published: int | None = None) -> Manifest:
    """``syslog_port`` is where the process listens (0 = no listener); ``syslog_published``
    is the port senders use when the container's port is published under another number."""
    endpoints = []
    if syslog_port > 0:
        endpoint = {"name": "syslog", "protocol": "udp", "port": syslog_port,
                    "description": "Syslog intake (RFC 5424 and BSD). No authentication."}
        if syslog_published:
            endpoint["published_port"] = syslog_published
        endpoints.append(endpoint)
    return Manifest(name=MODULE, version=__version__, port=port, capabilities=("cpu",),
                    needs=("db",), tools=TOOLS, config_schema=SenseConfig.model_json_schema(),
                    schema=SCHEMA, endpoints=tuple(endpoints))
