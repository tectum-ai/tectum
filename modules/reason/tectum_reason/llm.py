"""Talking to model endpoints: list models, chat, embed. Ollama and OpenAI-compatible.

Every call has a hard timeout. Nothing here retries: a model that does not
answer is recorded as not having answered, which is itself a result. Nothing
here pulls, deletes or unloads a model; it lists, reads what is resident, and asks.
Every request to an Ollama endpoint carries ``keep_alive`` (``models.keep_alive``),
so a model loaded for Tectum leaves the host's memory soon after.

Every chat call to an Ollama endpoint also carries ``think`` (``models.think``, false by
default, or the model entry's own): a small reasoning model left to think can spend its
whole budget on it and return no answer. A server or model that rejects the field is
asked again without it, and is not sent it again. OpenAI-compatible endpoints are not
sent it (the API has no such field).
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
from tectum_common.modelguard import DEFAULT_KEEP_ALIVE, resident_models

_EMBED_HINTS = ("embed", "bge-", "e5-", "minilm", "arctic-embed", "gte-")
_THINK = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)


class ModelError(Exception):
    """A model call failed. ``unreachable`` = the endpoint itself did not answer."""

    def __init__(self, message: str, *, unreachable: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.unreachable = unreachable
        self.status = status   # the HTTP status, when the endpoint answered with an error


@dataclass(frozen=True)
class ModelInfo:
    name: str
    endpoint: str          # endpoint name
    kind: str
    url: str
    size_gb: float | None  # file size; None when the endpoint does not say
    family: str = ""
    local: bool = True     # counts against the VRAM budget

    @property
    def is_embedding(self) -> bool:
        n = self.name.lower()
        return "bert" in self.family.lower() or any(h in n for h in _EMBED_HINTS)


@dataclass
class ChatResult:
    content: str
    thinking: str = ""
    duration_ms: int = 0
    tokens_in: int | None = None
    tokens_out: int | None = None


def split_thinking(raw: str) -> tuple[str, str]:
    """(thinking, answer): reasoning models wrap their scratch work in <think> tags."""
    thinking = "\n".join(m.strip() for m in _THINK.findall(raw))
    return thinking, _THINK.sub("", raw).strip()


def _rejects_think(exc: ModelError) -> bool:
    """The server refused the request because of the ``think`` field (HTTP 400 naming it)."""
    return exc.status is not None and 400 <= exc.status < 500 and "think" in str(exc).lower()


@dataclass
class ModelClient:
    transport: httpx.AsyncBaseTransport | None = None
    api_key: str = ""                            # for endpoints that name no key of their own
    keep_alive: str | int = DEFAULT_KEEP_ALIVE   # kept current by ModelDirectory.lineup()
    # endpoint url -> the environment variable holding its key (`api_key_env` in
    # models.endpoints); kept current by ModelDirectory.lineup(). An endpoint that names
    # a variable gets that key and no other; one whose variable is unset gets none.
    key_envs: dict[str, str] = field(default_factory=dict)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)
    _client: httpx.AsyncClient | None = field(default=None, init=False, repr=False)
    # (endpoint url, model) that rejected the ``think`` field: never sent it again
    no_think: set[tuple[str, str]] = field(default_factory=set, repr=False)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self.transport, trust_env=False)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self, url: str = "") -> dict[str, str]:
        key = self.api_key
        owner = max((base for base in self.key_envs if url == base or url.startswith(base + "/")),
                    key=len, default=None)
        if owner is not None:
            key = self.environ.get(self.key_envs[owner]) or ""
        return {"Authorization": f"Bearer {key}"} if key else {}

    @staticmethod
    def _v1(url: str) -> str:
        return url if url.endswith("/v1") else f"{url}/v1"

    async def _request(self, method: str, url: str, timeout_s: float, **kwargs: Any) -> Any:
        try:
            async with asyncio.timeout(timeout_s):  # the hard cap, whatever the socket does
                resp = await self._http().request(
                    method, url, timeout=httpx.Timeout(timeout_s, connect=min(10.0, timeout_s)),
                    headers=self._headers(url), **kwargs,
                )
        except TimeoutError:
            raise ModelError(f"no answer within {timeout_s:g}s", unreachable=True) from None
        except httpx.TransportError as exc:
            raise ModelError(f"endpoint unreachable: {type(exc).__name__}", unreachable=True) from None
        if resp.status_code >= 500:
            raise ModelError(f"HTTP {resp.status_code}", unreachable=resp.status_code in (502, 503, 504),
                             status=resp.status_code)
        if resp.status_code >= 400:
            raise ModelError(f"HTTP {resp.status_code}: {resp.text[:120]}", status=resp.status_code)
        try:
            return resp.json()
        except ValueError:
            raise ModelError("reply is not JSON") from None

    async def list_models(self, endpoint: dict[str, Any], timeout_s: float = 5.0) -> list[ModelInfo]:
        """What the endpoint actually has. Raises ModelError when it cannot be asked."""
        name, kind, url = endpoint["name"], endpoint["kind"], endpoint["url"]
        if kind == "ollama":
            data = await self._request("GET", f"{url}/api/tags", timeout_s)
            out = []
            for m in data.get("models") or []:
                if not isinstance(m, dict) or not m.get("name"):
                    continue
                size = m.get("size")
                out.append(ModelInfo(
                    name=str(m["name"]), endpoint=name, kind=kind, url=url,
                    size_gb=round(size / 1e9, 2) if isinstance(size, (int, float)) and size > 0 else None,
                    family=str((m.get("details") or {}).get("family") or ""),
                ))
            return list({m.name: m for m in out}.values())
        data = await self._request("GET", f"{self._v1(url)}/models", timeout_s)
        return [
            # An OpenAI-compatible endpoint does not say what a model weighs. It is treated as
            # running elsewhere: it does not count against the local VRAM budget.
            ModelInfo(name=str(m["id"]), endpoint=name, kind=kind, url=url, size_gb=None, local=False)
            for m in data.get("data") or [] if isinstance(m, dict) and m.get("id")
        ]

    async def version(self, endpoint: dict[str, Any], timeout_s: float = 5.0) -> str:
        """Is the endpoint up? Ollama: ``GET /api/version`` (its version). An OpenAI-compatible
        server has no such route; its model list stands in. Raises ModelError."""
        if endpoint["kind"] == "ollama":
            data = await self._request("GET", f"{endpoint['url']}/api/version", timeout_s)
            return str(data.get("version") or "") if isinstance(data, dict) else ""
        await self._request("GET", f"{self._v1(endpoint['url'])}/models", timeout_s)
        return ""

    async def resident(self, endpoint: dict[str, Any], timeout_s: float = 5.0) -> dict[str, float]:
        """{model: GB in memory} on an Ollama endpoint right now (``/api/ps``). Raises
        ModelError when it cannot be read. Another kind of endpoint holds nothing of ours."""
        if endpoint["kind"] != "ollama":
            return {}
        return resident_models(await self._request("GET", f"{endpoint['url']}/api/ps", timeout_s))

    async def chat(self, model: ModelInfo, messages: list[dict[str, str]], *, timeout_s: float,
                   temperature: float = 0.2, json_mode: bool = False,
                   keep_alive: str | int | None = None,
                   think: bool | str | None = None) -> ChatResult:
        """``keep_alive`` for this one call; 0 makes an Ollama server drop the model as soon
        as it has answered. None: the lineup's ``models.keep_alive``. ``think`` is sent to
        an Ollama endpoint as given (None: the field is left out)."""
        started = time.monotonic()
        separate_thinking = ""
        if model.kind == "ollama":
            body: dict[str, Any] = {"model": model.name, "messages": messages, "stream": False,
                                    "keep_alive": self.keep_alive if keep_alive is None else keep_alive,
                                    "options": {"temperature": temperature}}
            if json_mode:
                body["format"] = "json"
            key = (model.url, model.name)
            if think is not None and key not in self.no_think:
                body["think"] = think
            url = f"{model.url}/api/chat"
            try:
                data = await self._request("POST", url, timeout_s, json=body)
            except ModelError as exc:
                if "think" not in body or not _rejects_think(exc):
                    raise
                # An older server, or a model without the capability: ask once more without it.
                self.no_think.add(key)
                body.pop("think")
                remaining = max(1.0, timeout_s - (time.monotonic() - started))
                data = await self._request("POST", url, remaining, json=body)
            message = data.get("message") or {}
            raw = message.get("content")
            if isinstance(message.get("thinking"), str):
                separate_thinking = message["thinking"].strip()
            tokens = (data.get("prompt_eval_count"), data.get("eval_count"))
        else:
            body = {"model": model.name, "messages": messages, "temperature": temperature}
            data = await self._request("POST", f"{self._v1(model.url)}/chat/completions",
                                       timeout_s, json=body)
            try:
                raw = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                raw = None
            usage = data.get("usage") or {}
            tokens = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
        if not isinstance(raw, str) or not raw.strip():
            raise ModelError("model returned only its reasoning, no answer" if separate_thinking
                             else "model returned no text")
        thinking, content = split_thinking(raw)
        thinking = "\n".join(t for t in (separate_thinking, thinking) if t)
        if not content:
            raise ModelError("model returned only its reasoning, no answer")
        return ChatResult(content=content, thinking=thinking,
                          duration_ms=int((time.monotonic() - started) * 1000),
                          tokens_in=tokens[0] if isinstance(tokens[0], int) else None,
                          tokens_out=tokens[1] if isinstance(tokens[1], int) else None)

    async def embed(self, endpoint: dict[str, Any], model: str, texts: list[str], *,
                    timeout_s: float) -> list[list[float]]:
        """One vector per text, in order. Raises ModelError."""
        if not texts:
            return []
        texts = [t[:8000] for t in texts]
        if endpoint["kind"] == "ollama":
            data = await self._request("POST", f"{endpoint['url']}/api/embed", timeout_s,
                                       json={"model": model, "input": texts,
                                             "keep_alive": self.keep_alive})
            vectors = data.get("embeddings")
        else:
            data = await self._request("POST", f"{self._v1(endpoint['url'])}/embeddings", timeout_s,
                                       json={"model": model, "input": texts})
            vectors = [d.get("embedding") for d in data.get("data") or [] if isinstance(d, dict)]
        if (not isinstance(vectors, list) or len(vectors) != len(texts)
                or not all(isinstance(v, list) and v for v in vectors)):
            raise ModelError("embedding reply does not match the request")
        out = [[float(x) for x in v] for v in vectors]
        if not all(math.isfinite(x) for v in out for x in v):
            raise ModelError("embedding reply has non-finite values")
        return out
