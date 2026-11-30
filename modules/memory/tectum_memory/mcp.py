"""The module's MCP tools, served by tectum_common's McpServer."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ValidationError
from tectum_common import McpServer, ToolError

from . import MODULE, __version__
from .service import MemoryService, RecallRequest, StoreRequest

_INTENTS = ["news", "reference", "logs", "network", "direct"]


def _validated(model: type[BaseModel], args: dict[str, Any]) -> Any:
    try:
        return model.model_validate(args)
    except ValidationError as exc:
        raise ToolError("; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])) from None


def build_mcp(service: MemoryService) -> McpServer:
    mcp = McpServer(f"tectum-{MODULE}", __version__)

    @mcp.tool(
        description=(
            "Remember an answer under the question it answers. How long it is kept depends on "
            "intent (news: about a day, reference: weeks, direct facts: a year). Link the fetch "
            "request and documents the answer was built from."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["query", "content"],
            "properties": {
                "query": {"type": "string", "maxLength": 2000},
                "content": {"type": "string"},
                "intent": {"type": "string", "enum": _INTENTS},
                "ttl_days": {"type": "number", "minimum": 0},
                "topic": {"type": "string"},
                "source_type": {"type": "string"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "fetch_request_id": {"type": "integer"},
                "fetch_document_ids": {"type": "array", "items": {"type": "integer"}},
                "meta": {"type": "object"},
            },
        },
    )
    async def memory_store(args: dict[str, Any]) -> dict[str, Any]:
        return await service.store(_validated(StoreRequest, args))

    @mcp.tool(
        description=(
            "Look for a fresh remembered answer to a question. hit is false when nothing is "
            "close enough. mode is 'semantic' normally; 'fulltext' (degraded: true) means no "
            "embedding model was reachable and matches are by shared words only."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "maxLength": 2000},
                "threshold": {"type": "number", "minimum": 0, "maximum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "intent": {"type": "string", "enum": _INTENTS},
            },
        },
    )
    async def memory_recall(args: dict[str, Any]) -> dict[str, Any]:
        return await service.recall(_validated(RecallRequest, args))

    @mcp.tool(
        description="Delete remembered entries by id. Deletion is permanent.",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["ids"],
            "properties": {"ids": {"type": "array", "items": {"type": "integer"},
                                   "minItems": 1, "maxItems": 500}},
        },
    )
    async def memory_forget(args: dict[str, Any]) -> dict[str, Any]:
        ids = args["ids"]
        if (not ids or len(ids) > 500
                or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids)):
            raise ToolError("ids must be a list of 1 to 500 integers")
        return await service.forget(ids)

    return mcp
