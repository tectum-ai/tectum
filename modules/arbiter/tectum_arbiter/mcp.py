"""The arbiter's MCP tools: the same four things as its HTTP API."""

from __future__ import annotations

from typing import Any

from tectum_common import McpServer, ToolError
from tectum_common.modelguard import PRIORITIES

from . import MODULE, __version__
from .engine import LeaseError

_LEASE_ID = {"type": "object", "additionalProperties": False, "required": ["lease_id"],
             "properties": {"lease_id": {"type": "string"}}}


def build_mcp(service: Any) -> McpServer:
    """`service` has state(), request(identity, body), renew(id, identity), release(id, identity)."""
    mcp = McpServer(f"tectum-{MODULE}", __version__)

    def who(ctx: Any) -> str:
        return ctx.principal.sub if ctx is not None and ctx.principal is not None else "unknown"

    @mcp.tool(
        description="What is using the model host's GPUs right now: the cards, the models in "
                    "memory, who holds a lease and why, other work that was seen (image "
                    "generation, other programs), who is waiting and for about how long, and "
                    "when scheduled work is next due. Read-only.",
        input_schema={"type": "object", "additionalProperties": False, "properties": {}},
    )
    async def arbiter_state(args: dict[str, Any]) -> dict[str, Any]:
        return await service.state()

    @mcp.tool(
        description="Ask for the model host before loading models. Returns granted: true with a "
                    "lease (renew it every renew_every_s, release it when done), or busy: true "
                    "with who has the host, why, about how long (eta_s) and your position; keep "
                    "your place by renewing lease_id. Interactive goes ahead of normal and "
                    "background, but running work is never interrupted.",
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["purpose"],
            "properties": {
                "holder": {"type": "string", "maxLength": 64, "description": "Name shown to people."},
                "purpose": {"type": "string", "maxLength": 200,
                            "description": "One sentence a person can read: what the host is needed for."},
                "models": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
                "vram_gb": {"type": "number", "minimum": 0},
                "priority": {"type": "string", "enum": list(PRIORITIES)},
                "max_s": {"type": "number", "minimum": 1},
                "exclusive": {"type": "boolean",
                              "description": "The whole host, for a large model. Needs a client "
                                             "profile that allows it."},
                "run_id": {"type": ["string", "integer"]},
            },
        },
    )
    async def arbiter_lease(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
        try:
            return (await service.request(who(ctx), args))[1]
        except LeaseError as exc:
            raise ToolError(exc.message) from None

    @mcp.tool(description="Keep a lease, or a place in the queue. The reply says whether it is "
                          "granted now or still waiting.", input_schema=_LEASE_ID)
    async def arbiter_renew(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
        try:
            return (await service.renew(str(args["lease_id"]), who(ctx)))[1]
        except LeaseError as exc:
            raise ToolError(exc.message) from None

    @mcp.tool(description="Give the host back. Models this lease loaded are unloaded, unless "
                          "another lease uses them.", input_schema=_LEASE_ID)
    async def arbiter_release(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
        try:
            return await service.release(str(args["lease_id"]), who(ctx))
        except LeaseError as exc:
            raise ToolError(exc.message) from None

    return mcp
