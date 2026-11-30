"""Embedding client. The model is optional and may be on a host that is off.

``embed()`` returns a vector or ``None``; it never raises. After a failure the
endpoint is left alone for ``cooldown_s`` so an outage costs one timeout, not
one per request. The endpoint is ``memory.embed``: a named entry of
``models.endpoints`` that core resolves, plus a model name.

Models trained with task prefixes (nomic-embed-text: ``search_document: `` for what
is stored, ``search_query: `` for what is looked up) get them from
``memory.embed.prefixes``. The tag stored beside a vector names the model and its
document prefix, so vectors made another way are re-embedded, never compared.

With more than one model server in ``models.endpoints`` (the pool,
tectum_common.modelpool), the model goes to the highest-priority healthy server that
has it; one that is down is passed over with a warning. ``memory.embed.endpoint`` is
used when the pool cannot be read (core away) or no healthy server has the model, and
always when ``memory.embed.pin_endpoint`` is set (embeddings stay on that server). The
GPU arbiter is asked for a lease only when the server chosen is the one on its host.

The model host is shared (tectum_common.modelguard): only the named model is used, it is
refused when larger than ``models.max_model_gb`` unless ``memory.embed.allow_large`` is
set, and every Ollama request carries ``models.keep_alive`` so the model leaves again.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
from tectum_common.arbiter import Busy, LeaseKeeper, plain_room_check
from tectum_common.modelguard import SizeGate, endpoint_allows_large
from tectum_common.modelpool import (HttpProbe, ModelPool, PoolEndpoint, arbiter_endpoints,
                                     managed_by_arbiter, pool_endpoints)

from .config import MemoryConfig

log = logging.getLogger("tectum.memory.embed")

MAX_EMBED_CHARS = 8000


_MODELS_TTL_S = 60.0   # the models section (the pool) is read from core again after this


@dataclass(frozen=True)
class Endpoint:
    kind: str
    url: str
    model: str
    name: str = ""
    gpu_total_gb: float | None = None
    managed: bool = True        # on the arbiter's host: ask it for a lease


def to_literal(vector: list[float]) -> str:
    """pgvector text form."""
    return "[" + ",".join(f"{v:.8g}" for v in vector) + "]"


class Embedder:
    def __init__(
        self,
        config: Callable[[], MemoryConfig],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        api_key: str = "",
        clock: Callable[[], float] = time.monotonic,
        keeper: LeaseKeeper | None = None,
        models: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._config = config
        self._models_source = models      # the shared models section (core), for the pool
        self._shared: Any = None
        self._shared_at = -math.inf
        self.pool = ModelPool(probe=HttpProbe(transport=transport, timeout_s=min(
            5.0, config().embed.timeout_s)), clock=clock)
        self.routed_to: str | None = None   # the endpoint the last vector came from
        self._keeper = keeper             # asks the arbiter for the model host, if there is one
        self.busy: Busy | None = None     # why the last call was skipped: the host is in use
        self._transport = transport
        self._api_key = api_key
        self._clock = clock
        self._skip_until = 0.0
        self._gate = SizeGate(clock)
        self.state: str = "untried"  # untried | ok | unreachable | unconfigured | refused | busy
        self.refused: str | None = None   # why the named model may not be used

    def endpoint(self) -> Endpoint | None:
        target = self._config().embed.target()
        return Endpoint(*target) if target else None

    @property
    def model(self) -> str | None:
        endpoint = self.endpoint()
        return endpoint.model if endpoint else None

    @property
    def label(self) -> str | None:
        """The tag for vectors made now: model plus document prefix (see EmbedConfig.label)."""
        return self._config().embed.label() if self.endpoint() else None

    async def _pool_endpoints(self) -> list[PoolEndpoint]:
        if self._models_source is not None and self._clock() - self._shared_at >= _MODELS_TTL_S:
            self._shared_at = self._clock()
            try:
                self._shared = await self._models_source()
            except Exception as exc:  # noqa: BLE001 - core away: the last copy, or the configured endpoint
                log.debug("models section unavailable", extra={"reason": type(exc).__name__})
        shared = self._shared if isinstance(self._shared, dict) else {}
        return pool_endpoints(shared.get("endpoints"))

    async def route(self) -> Endpoint | None:
        """Where the model is asked now: the pool's choice, else memory.embed.endpoint."""
        target = self.endpoint()
        model = self._config().embed.model.strip()
        if not model:
            return None
        eps = await self._pool_endpoints()
        if not eps:
            return target
        managed = arbiter_endpoints(eps)
        pinned = self._config().embed.pin_endpoint and target is not None
        r = None
        if not pinned:   # pinned: the named endpoint only, whatever the pool would choose
            self.pool.configure(eps)
            await self.pool.refresh()
            r = self.pool.route(model)
        if r is not None:
            ep = r.endpoint
            return Endpoint(ep.kind, ep.url, model, name=ep.name, gpu_total_gb=ep.gpu_total_gb,
                            managed=ep.kind == "ollama" and managed_by_arbiter(ep.name, managed))
        if target is None:
            return None
        named = next((e for e in eps if e.url == target.url), None)
        return Endpoint(target.kind, target.url, model, name=named.name if named else "",
                        gpu_total_gb=named.gpu_total_gb if named else None,
                        managed=managed_by_arbiter(named.name, managed) if named else managed is None)

    def available(self) -> bool:
        """Configured and not cooling down after a failure."""
        if self.endpoint() is None and not (self.pool.endpoints and self._config().embed.model.strip()):
            self.state = "unconfigured"
            return False
        return self._clock() >= self._skip_until

    async def embed(self, text: str, role: str = "query") -> tuple[list[float], str] | None:
        """(vector, tag) for the text, or None when no model can be reached.

        `role` is "stored" for the text an entry is indexed by and "query" for text being
        looked up; it selects the task prefix, if the model has one. Stored text gets the
        prefix `memory.embed.stored_as` names (the query prefix by default: what memory
        stores and what it is asked are both questions). "document" forces that prefix."""
        if self._clock() < self._skip_until:
            return None
        endpoint = await self.route()
        if endpoint is None:
            self.state = "unconfigured"
            return None
        try:
            embed_cfg = self._config().embed
            max_gb, keep_alive = embed_cfg.policy()
            self.refused = await self._refusal(
                endpoint, max_gb,
                embed_cfg.allow_large or endpoint_allows_large(embed_cfg.endpoint))
            if self.refused is not None:
                if self.state != "refused":
                    log.error("embedding model refused", extra={"reason": self.refused})
                self.state = "refused"
                return None
            self.busy = await self._turn(endpoint, embed_cfg)
            if self.busy is not None:
                # The host is in use and loading the model now would push other work out:
                # no vector this time. Callers already cope (full-text recall, a queued job).
                self.state = "busy"
                return None
            prefix = embed_cfg.stored_prefix() if role == "stored" else embed_cfg.prefix_for(role)
            prefixed = prefix + text
            vector = await self._call(endpoint, prefixed[:MAX_EMBED_CHARS], keep_alive)
            self.state = "ok"
            self.routed_to = endpoint.name or None
            return vector, embed_cfg.label()
        except Exception as exc:
            if self.state != "unreachable":
                log.warning("embedding model unavailable", extra={"reason": type(exc).__name__})
            self.state = "unreachable"
            self._skip_until = self._clock() + self._config().embed.cooldown_s
            self.pool.invalidate()   # ask every server again: another may have the model
            return None

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}

    async def _refusal(self, endpoint: Endpoint, max_gb: float, allow_large: bool) -> str | None:
        """The size cap: asks the server what the model weighs (cached). Raises when the
        server cannot be asked, which the caller treats like any other outage."""
        async with httpx.AsyncClient(
            timeout=self._config().embed.timeout_s, transport=self._transport, trust_env=False
        ) as client:
            return await self._gate.refusal(
                client, kind=endpoint.kind, url=endpoint.url, model=endpoint.model,
                max_gb=max_gb, allow_large=allow_large, headers=self._headers())

    async def _turn(self, endpoint: Endpoint, embed_cfg) -> Busy | None:
        """Is it this module's turn on the model host? None = go ahead. With an arbiter
        registered it decides (a lease, kept while calls keep coming); without one the
        server's own /api/ps is read and the model is not loaded where it would not fit."""
        if endpoint.kind != "ollama":
            return None   # served elsewhere: not ours to count
        size = self._gate.size_gb(endpoint.url, endpoint.model)
        need_gb = round((size if size is not None else 1.0) * 1.2, 2)
        if self._keeper is not None and endpoint.managed:
            turn = await self._keeper.ensure(endpoint.model, need_gb)
            if turn is True:
                return None
            if isinstance(turn, Busy):
                return turn
        total = endpoint.gpu_total_gb if endpoint.gpu_total_gb is not None else (
            embed_cfg.endpoint.get("gpu_total_gb") if isinstance(embed_cfg.endpoint, dict) else None)
        async with httpx.AsyncClient(
            timeout=embed_cfg.timeout_s, transport=self._transport, trust_env=False
        ) as client:
            return await plain_room_check(
                client, url=endpoint.url, model=endpoint.model, need_gb=need_gb,
                gpu_total_gb=total if isinstance(total, (int, float)) else None, headers=self._headers())

    async def _call(self, endpoint: Endpoint, text: str, keep_alive: str | int) -> list[float]:
        timeout = self._config().embed.timeout_s
        headers = self._headers()
        async with httpx.AsyncClient(
            timeout=timeout, transport=self._transport, trust_env=False
        ) as client:
            if endpoint.kind == "openai":
                base = endpoint.url
                url = f"{base}/embeddings" if base.endswith("/v1") else f"{base}/v1/embeddings"
                resp = await client.post(
                    url, json={"model": endpoint.model, "input": text}, headers=headers
                )
                resp.raise_for_status()
                raw = resp.json()["data"][0]["embedding"]
            else:
                resp = await client.post(
                    f"{endpoint.url}/api/embed",
                    json={"model": endpoint.model, "input": text, "keep_alive": keep_alive},
                    headers=headers,
                )
                if resp.status_code == 404:  # older servers only have the previous route
                    resp = await client.post(
                        f"{endpoint.url}/api/embeddings",
                        json={"model": endpoint.model, "prompt": text, "keep_alive": keep_alive},
                        headers=headers,
                    )
                    resp.raise_for_status()
                    raw = resp.json()["embedding"]
                else:
                    resp.raise_for_status()
                    raw = resp.json()["embeddings"][0]
        if not isinstance(raw, list) or not raw or len(raw) > 16000:
            raise ValueError("embedding reply has no usable vector")
        vector = [float(v) for v in raw]
        if not all(math.isfinite(v) for v in vector) or not any(vector):
            raise ValueError("embedding reply is not a finite, non-zero vector")
        return vector
