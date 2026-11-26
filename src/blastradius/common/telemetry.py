"""OpenTelemetry tracing setup (D-070).

`service.name` is the only resource attribute that names the component. With no OTLP
endpoint (unit tests, local runs) spans are created but not exported.
"""

from __future__ import annotations

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

EXCLUDED_URLS = "/healthz,/metrics"
BATCH_SCHEDULE_DELAY_MS = 1000


def make_tracer_provider(service_name: str, otlp_endpoint: str | None) -> TracerProvider:
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(endpoint=otlp_endpoint.rstrip("/") + "/v1/traces")
        provider.add_span_processor(
            BatchSpanProcessor(exporter, schedule_delay_millis=BATCH_SCHEDULE_DELAY_MS)
        )
    return provider


def setup_tracing(service_name: str, otlp_endpoint: str | None) -> TracerProvider:
    """Create the provider and make it the global one (service entry points only)."""
    provider = make_tracer_provider(service_name, otlp_endpoint)
    trace.set_tracer_provider(provider)
    return provider


def instrument_fastapi(app: FastAPI, provider: TracerProvider) -> None:
    """Server spans for every route except /healthz and /metrics.

    The ASGI "receive" and "send" sub-spans are left out: they add two spans per
    request and carry no RCA evidence (decision logged in MORNING_REPORT.md).
    """
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls=EXCLUDED_URLS,
        exclude_spans=["receive", "send"],
    )
