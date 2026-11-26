from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import instrument_fastapi


def _sample(metrics: ServiceMetrics, name: str, labels: dict) -> float | None:
    return metrics.registry.get_sample_value(name, labels)


def _app(metrics: ServiceMetrics) -> FastAPI:
    app = FastAPI()
    install_healthz(app)
    install_metrics(app, metrics)

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict:
        return {"id": item_id}

    @app.get("/boom")
    async def boom() -> dict:
        raise RuntimeError("boom")

    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_route_template_is_the_label() -> None:
    metrics = ServiceMetrics("svc")
    async with _client(_app(metrics)) as client:
        await client.get("/items/1")
        await client.get("/items/2")
    labels = {"service": "svc", "route": "/items/{item_id}", "status": "200"}
    assert _sample(metrics, "http_server_requests_total", labels) == 2
    hist = {"service": "svc", "route": "/items/{item_id}"}
    assert _sample(metrics, "http_server_request_duration_seconds_count", hist) == 2
    assert _sample(metrics, "http_server_in_flight_requests", {"service": "svc"}) == 0


async def test_healthz_and_metrics_not_counted() -> None:
    metrics = ServiceMetrics("svc")
    async with _client(_app(metrics)) as client:
        assert (await client.get("/healthz")).status_code == 200
        body = (await client.get("/metrics")).text
    assert "http_server_requests_total" in body
    for route in ("/healthz", "/metrics"):
        labels = {"service": "svc", "route": route, "status": "200"}
        assert _sample(metrics, "http_server_requests_total", labels) is None


async def test_unhandled_error_counted_as_500() -> None:
    metrics = ServiceMetrics("svc")
    async with _client(_app(metrics)) as client:
        assert (await client.get("/boom")).status_code == 500
    labels = {"service": "svc", "route": "/boom", "status": "500"}
    assert _sample(metrics, "http_server_requests_total", labels) == 1


async def test_unknown_path_uses_fixed_label() -> None:
    metrics = ServiceMetrics("svc")
    async with _client(_app(metrics)) as client:
        assert (await client.get("/nope/123")).status_code == 404
    labels = {"service": "svc", "route": "unmatched", "status": "404"}
    assert _sample(metrics, "http_server_requests_total", labels) == 1


@pytest.mark.parametrize("path", ["/healthz", "/metrics"])
async def test_excluded_paths_not_traced(span_capture, path: str) -> None:
    cap = span_capture("svc")
    metrics = ServiceMetrics("svc")
    app = _app(metrics)
    instrument_fastapi(app, cap.provider)
    async with _client(app) as client:
        await client.get(path)
        await client.get("/items/7")
    names = [s.name for s in cap.spans()]
    assert names == ["GET /items/{item_id}"]
    assert cap.spans()[0].resource.attributes["service.name"] == "svc"
