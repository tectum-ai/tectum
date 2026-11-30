"""The module's MCP tools, served by tectum_common's McpServer."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tectum_common import McpServer, ToolError

from . import MODULE, __version__
from .service import MAX_WAIT_S, AskRequest, NotAllowed, NotFound, ReasonService


def build_mcp(service: ReasonService) -> McpServer:
    mcp = McpServer(f"tectum-{MODULE}", __version__)

    @mcp.tool(
        description=(
            "Ask a question. Several different models answer the same prompt; their answers "
            "are compared claim by claim and a synthesis is written that cites which models "
            "backed each claim and shows contested claims as contested. Returns at once "
            "with a run_id and its state: done (answered from memory, synthesis included) "
            "or queued. A queued run takes minutes; poll reason_status with the run_id until "
            "state is done or failed, and do not ask again. wait_seconds (0 to 25, default 0) "
            "waits that long for a quick finish first. If the model host is busy with other "
            "work the reply has busy: true with who has it, why and about how long; that is "
            "not an error and the run keeps its place. If the model host is off the run "
            "waits and is answered when it returns."
        ),
        input_schema={
            "type": "object", "additionalProperties": False, "required": ["question"],
            "properties": {
                "question": {"type": "string", "maxLength": 2000},
                "use_memory": {"type": "boolean"},
                "grounding": {"type": "string", "enum": ["auto", "always", "never"]},
                "fetch_mode": {"type": "string", "enum": ["quick", "standard", "deep"]},
                "models": {"type": "array", "items": {"type": "string"}, "maxItems": 8,
                           "description": "The models that answer, for this run only. Any "
                                          "models the host has; at most models.max_contributors."},
                "synthesis_model": {"type": "string",
                                    "description": "The model that writes the synthesis, for this run."},
                "allow_large": {"type": "boolean",
                                "description": "Allow models above the size cap. Needs the master "
                                               "key or a scoped key that has allow_large."},
                "topic": {"type": "string"},
                "store": {"type": "boolean"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": MAX_WAIT_S, "default": 0},
            },
        },
    )
    async def reason_ask(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
        args = dict(args)
        wait = args.pop("wait_seconds", 0) or 0
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
            raise ToolError(f"wait_seconds: a number from 0 to {MAX_WAIT_S:g}")
        wait = min(float(wait), MAX_WAIT_S)   # more is not an error; the caller polls anyway
        try:
            req = AskRequest.model_validate(args)
        except ValidationError as exc:
            raise ToolError("; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])) from None
        caller = ctx.principal.sub if ctx is not None and ctx.principal is not None else None
        try:
            out = await service.ask(req, caller=caller)
        except NotAllowed as exc:
            raise ToolError(str(exc)) from None
        if wait > 0 or out["state"] == "done":
            run = await service.wait(out["run_id"], wait)
            out.update(state=run["state"], synthesis=run["synthesis"], agreement=run["agreement"],
                       claim_counts=run["claim_counts"], notes=run["notes"], error=run["error"])
            service.with_busy(out, run)     # still waiting for the host: say who has it, not an error
        if out["state"] not in ("done", "failed"):
            out["next"] = service.next_step(out["run_id"], out["state"])
        return out

    @mcp.tool(
        description="State and result of a run: queued, running, done or failed; the "
                    "synthesis, the agreement score, claim counts by label and which models answered.",
        input_schema={"type": "object", "additionalProperties": False, "required": ["run_id"],
                      "properties": {"run_id": {"type": "integer"}}},
    )
    async def reason_status(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await service.status(args["run_id"])
        except NotFound:
            raise ToolError("no such run") from None

    @mcp.tool(
        description="Recent runs, newest first, with state, agreement and the number of "
                    "contested claims.",
        input_schema={"type": "object", "additionalProperties": False, "properties": {
            "state": {"type": "string", "enum": ["queued", "running", "done", "failed"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            "offset": {"type": "integer", "minimum": 0}}},
    )
    async def reason_runs(args: dict[str, Any]) -> dict[str, Any]:
        return await service.runs(state=args.get("state"),
                                  limit=max(1, min(int(args.get("limit", 20)), 200)),
                                  offset=max(0, int(args.get("offset", 0))))

    @mcp.tool(
        description=(
            "The divergence report of one run: every model's raw answer, the pairwise "
            "similarity matrix, the claim table (each claim labelled consensus, majority, "
            "contested or solo, with the models behind it and each model's wording) and each "
            "model's drift from the group."
        ),
        input_schema={"type": "object", "additionalProperties": False, "required": ["run_id"],
                      "properties": {"run_id": {"type": "integer"}}},
    )
    async def reason_divergence(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await service.divergence(args["run_id"])
        except NotFound:
            raise ToolError("no such run") from None

    @mcp.tool(
        description=(
            "How far each model has sat from the group over time: per-run drift history and a "
            "per-model summary (mean and max drift, solo and contested claims). Filter by "
            "model, topic or intent."
        ),
        input_schema={"type": "object", "additionalProperties": False, "properties": {
            "model": {"type": "string"}, "topic": {"type": "string"},
            "intent": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}},
    )
    async def reason_model_drift(args: dict[str, Any]) -> dict[str, Any]:
        return await service.model_drift(
            model=args.get("model"), topic=args.get("topic"), intent=args.get("intent"),
            limit=max(1, min(int(args.get("limit", 100)), 1000)))

    return mcp
