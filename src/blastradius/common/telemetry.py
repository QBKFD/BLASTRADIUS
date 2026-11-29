"""OpenTelemetry tracing setup (D-070).

`service.name` is the only resource attribute that names the component. With no OTLP
endpoint (unit tests, local runs) spans are created but not exported.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Awaitable, Callable

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

EXCLUDED_URLS = "/healthz,/metrics"
BATCH_SCHEDULE_DELAY_MS = 1000


def make_tracer_provider(service_name: str, otlp_endpoint: str | None) -> TracerProvider:
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(TimedCallSpanProcessor())  # D-158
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


# --- client calls cut off by a timeout (D-158) -----------------------------
#
# The OpenTelemetry API records only exceptions that subclass Exception. A call
# cancelled from outside (asyncio.wait_for, asyncio.timeout) raises CancelledError,
# a BaseException, so the client span of the redis and httpx instrumentation ends
# with no status and no exception event. call_with_timeout (with
# TimedCallSpanProcessor on the provider) marks those spans while
# they are still open: status ERROR "timeout", error.type "timeout" and a
# TimeoutError exception event. Then it cancels the call and raises TimeoutError.

_TIMED_CALL: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "blastradius_timed_call", default=None
)
TIMEOUT_ERROR_TYPE = "timeout"


class TimedCallSpanProcessor(SpanProcessor):
    """Registers every client span started inside call_with_timeout, from any
    instrumentation (the async redis pipeline wrapper calls no request hook).
    on_start runs in the timed call's context, so the context variable is set."""

    def on_start(self, span, parent_context=None) -> None:
        spans = _TIMED_CALL.get()
        if spans is not None and span.kind == SpanKind.CLIENT:
            spans.append(span)

    def on_end(self, span) -> None:
        return None


def mark_timeout(span, timeout_s: float) -> None:
    if not span.is_recording():
        return
    span.set_attribute("error.type", TIMEOUT_ERROR_TYPE)
    span.record_exception(TimeoutError(f"call cut off by the {timeout_s * 1000:.0f} ms limit"))
    span.set_status(Status(StatusCode.ERROR, TIMEOUT_ERROR_TYPE))


async def call_with_timeout[T](make_call: Callable[[], Awaitable[T]], timeout_s: float) -> T:
    spans: list = []
    token = _TIMED_CALL.set(spans)
    try:
        task = asyncio.ensure_future(make_call())  # copies the context with `spans`
    finally:
        _TIMED_CALL.reset(token)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task in done:
        return task.result()
    for span in spans:
        mark_timeout(span, timeout_s)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
    raise TimeoutError(f"call cut off by the {timeout_s * 1000:.0f} ms limit")
