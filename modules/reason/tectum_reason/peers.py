"""Calls to the other modules: fetch (classify, ground) and memory (recall, store).

Each call carries a core-issued token for that module and has a timeout. None of
them is required: when a peer or core is unreachable the caller gets ``None`` and
carries on without that step, saying so in the run's notes.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

import httpx

from .config import ReasonConfig

log = logging.getLogger("tectum.reason.peers")


class Peers:
    def __init__(self, runtime, config: Callable[[], ReasonConfig]) -> None:
        self._rt = runtime
        self._config = config

    async def _call(self, module: str, method: str, url: str, *, json: Any = None,
                    timeout_s: float = 10.0) -> Any | None:
        try:
            token = await self._rt.token_for(module)
            resp = await self._rt.http.request(
                method, url, json=json, timeout=timeout_s,
                headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 401:
                self._rt.tokens.invalidate(module)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            log.info("peer call failed", extra={"peer": module, "reason": type(exc).__name__})
            return None

    async def classify(self, question: str) -> dict[str, Any] | None:
        """Intent and keywords from fetch's optimizer (no fetching)."""
        out = await self._call("fetch", "POST", f"{self._config().fetch_url}/classify",
                               json={"query": question}, timeout_s=12.0)
        return out if isinstance(out, dict) and out.get("intent") else None

    async def recall(self, question: str) -> dict[str, Any] | None:
        """The best fresh memory entry for this question, or None."""
        out = await self._call("memory", "POST", f"{self._config().memory_url}/memory/recall",
                               json={"query": question, "limit": 1})
        if isinstance(out, dict) and out.get("hit") and out.get("results"):
            return out["results"][0]
        return None

    async def ground(self, question: str, mode: str, wait_s: float) -> dict[str, Any] | None:
        """Fetch sources for the question and wait for the assembled context.
        Returns {request_id, context, document_ids} or None."""
        base = self._config().fetch_url
        submitted = await self._call("fetch", "POST", f"{base}/fetch",
                                     json={"query": question, "mode": mode})
        if not isinstance(submitted, dict) or "request_id" not in submitted:
            return None
        request_id = submitted["request_id"]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        state = submitted.get("state", "running")
        while state == "running" and loop.time() < deadline:
            await asyncio.sleep(min(2.0, max(0.05, deadline - loop.time())))
            status = await self._call("fetch", "GET", f"{base}/fetch/{request_id}")
            if not isinstance(status, dict):
                return None
            state = status.get("state", "running")
        if state == "running":
            return {"request_id": request_id, "context": "", "document_ids": [], "timed_out": True}
        context = await self._call("fetch", "GET", f"{base}/fetch/{request_id}/context")
        documents = await self._call("fetch", "GET", f"{base}/fetch/{request_id}/documents")
        ids = [d["id"] for d in (documents or {}).get("documents", []) if isinstance(d, dict)]
        return {"request_id": request_id, "document_ids": ids[:200],
                "context": (context or {}).get("context") or ""}

    async def remember(self, body: dict[str, Any]) -> int | None:
        out = await self._call("memory", "POST", f"{self._config().memory_url}/memory", json=body)
        return out.get("id") if isinstance(out, dict) and out.get("stored") else None
