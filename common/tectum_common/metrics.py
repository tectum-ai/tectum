"""Prometheus metrics every module exposes (contract section 1)."""

from __future__ import annotations

import time

from fastapi import FastAPI
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest


class Metrics:
    def __init__(self, module: str):
        self.module = module
        # One registry per app so several apps (and tests) can live in one process.
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "tectum_requests",  # exported as tectum_requests_total
            "HTTP requests handled.",
            ["module", "route", "status"],
            registry=self.registry,
        )
        self.seconds = Histogram(
            "tectum_request_seconds",
            "HTTP request duration in seconds.",
            ["module", "route"],
            registry=self.registry,
        )

        self.tool_calls = Counter(
            "tectum_tool_calls",  # exported as tectum_tool_calls_total
            "MCP tool calls handled.",
            ["module", "tool", "status"],
            registry=self.registry,
        )

    def observe_tool(self, tool: str, status: str) -> None:
        self.tool_calls.labels(self.module, tool, status).inc()

    def observe(self, route: str, status: int, seconds: float) -> None:
        self.requests.labels(self.module, route, str(status)).inc()
        self.seconds.labels(self.module, route).observe(seconds)

    def render(self) -> Response:
        return Response(generate_latest(self.registry), media_type=CONTENT_TYPE_LATEST)

    def install(self, app: FastAPI) -> None:
        app.add_middleware(_MetricsMiddleware, metrics=self)


class _MetricsMiddleware:
    """Pure ASGI (not BaseHTTPMiddleware), so streaming responses such as an MCP
    server-sent-event stream pass through untouched."""

    def __init__(self, app, metrics: Metrics):
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = [500]

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # Label with the route template, never the raw path: bounded cardinality.
            route = scope.get("route")
            label = getattr(route, "path", None)
            if label is None:
                # a plain ASGI route (no template) matched: its path is fixed
                label = scope.get("path", "unmatched") if "endpoint" in scope else "unmatched"
            self.metrics.observe(label, status[0], time.perf_counter() - start)
