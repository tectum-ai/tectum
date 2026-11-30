"""Target types the gateway can front."""

from .homeassistant import HomeAssistantTarget
from .base import Filtered, Target, TargetError, ToolFilter, ToolSpec, qualify, split_qualified, text_result
from .mcp_peer import McpPeer
from .openapi import OpenApiTarget
from .rest import RestTarget
from .ssh import SshTarget
from .synology import SynologyTarget

__all__ = [
    "Filtered", "HomeAssistantTarget", "McpPeer", "OpenApiTarget", "RestTarget", "SshTarget", "SynologyTarget",
    "Target", "TargetError", "ToolFilter", "ToolSpec",
    "qualify", "split_qualified", "text_result",
]
