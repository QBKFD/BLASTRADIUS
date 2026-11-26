"""Server-side Prometheus metrics (D-069).

Each app gets its own registry, so tests can build several apps in one process.
Only incoming requests are measured. Outgoing calls are visible only in spans.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI
from fastapi.responses import Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    ProcessCollector,
    generate_latest,
)

# Paths that are neither traced nor counted.
EXCLUDED_PATHS = frozenset({"/healthz", "/metrics"})

DURATION_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.2,
    0.3,
    0.5,
    0.75,
    1.0,
    1.5,
    2.0,
    3.0,
    5.0,
    10.0,
)

UNMATCHED_ROUTE = "unmatched"


class ServiceMetrics:
    def __init__(self, service: str, registry: CollectorRegistry | None = None) -> None:
        self.service = service
        self.registry = registry if registry is not None else CollectorRegistry()
        # Process CPU seconds and resident memory. Reads /proc, so it reports
        # nothing on macOS; in the containers it works.
        ProcessCollector(registry=self.registry)
        self.requests = Counter(
            "http_server_requests_total",
            "HTTP requests handled, by route and status.",
            ["service", "route", "status"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "http_server_request_duration_seconds",
            "HTTP request duration in seconds, by route.",
            ["service", "route"],
            buckets=DURATION_BUCKETS,
            registry=self.registry,
        )
        self.in_flight = Gauge(
            "http_server_in_flight_requests",
            "HTTP requests being handled.",
            ["service"],
            registry=self.registry,
        )

    def exposition(self) -> bytes:
        return generate_latest(self.registry)


class MetricsMiddleware:
    """Pure ASGI middleware that records request count, duration and in-flight."""

    def __init__(self, app: Any, metrics: ServiceMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in EXCLUDED_PATHS:
            await self.app(scope, receive, send)
            return

        status = 500

        async def send_wrapper(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        service = self.metrics.service
        in_flight = self.metrics.in_flight.labels(service=service)
        in_flight.inc()
        start = time.perf_counter()
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = time.perf_counter() - start
            in_flight.dec()
            route_obj = scope.get("route")
            route = getattr(route_obj, "path", None) or UNMATCHED_ROUTE
            self.metrics.requests.labels(service=service, route=route, status=str(status)).inc()
            self.metrics.duration.labels(service=service, route=route).observe(elapsed)


def install_metrics(app: FastAPI, metrics: ServiceMetrics) -> None:
    """Add the middleware and a /metrics route to an app."""
    app.add_middleware(MetricsMiddleware, metrics=metrics)

    @app.get("/metrics", include_in_schema=False)
    async def metrics_endpoint() -> Response:
        return Response(metrics.exposition(), media_type=CONTENT_TYPE_LATEST)


def install_healthz(app: FastAPI) -> None:
    """Process-only health check; does not check dependencies."""

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict:
        return {"status": "ok"}
