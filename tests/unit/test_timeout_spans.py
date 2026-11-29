"""D-158: a client call cut off by a timeout ends its span with status ERROR and
error.type "timeout", for the real redis and httpx instrumentation."""

from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.trace import StatusCode

from blastradius.common.telemetry import TimedCallSpanProcessor, call_with_timeout
from blastradius.gateway.app import GatewayDeps, GatewaySettings, create_app, make_redis


@contextlib.asynccontextmanager
async def silent_server():
    """Accepts TCP connections and never answers (what the gateway saw in F2)."""
    writers = []

    async def handle(reader, writer):
        writers.append(writer)
        await asyncio.sleep(3600)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        for w in writers:
            w.close()
        server.close()


def _cap(span_capture):
    cap = span_capture("gateway")
    cap.provider.add_span_processor(TimedCallSpanProcessor())  # as make_tracer_provider
    return cap


@contextlib.contextmanager
def redis_instrumented(provider):
    inst = RedisInstrumentor()
    inst.instrument(tracer_provider=provider)
    try:
        yield
    finally:
        inst.uninstrument()


def _redis(port: int, timeout_s: float):
    return make_redis(
        GatewaySettings(redis_host="127.0.0.1", redis_port=port, redis_timeout_s=timeout_s)
    )


async def _pipeline(redis):
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr("k")
        pipe.expire("k", 120)
        await pipe.execute()


def _timeout_marked(span) -> bool:
    types = [e.attributes.get("exception.type", "") for e in span.events if e.name == "exception"]
    return (
        span.status.status_code == StatusCode.ERROR
        and span.attributes.get("error.type") == "timeout"
        and any("timeout" in t.lower() for t in types)  # D-138 classifies this as timeout
    )


async def test_plain_wait_for_leaves_cancelled_redis_span_without_status(span_capture) -> None:
    """The behaviour seen in F2: documents why D-158 is needed."""
    cap = _cap(span_capture)
    async with silent_server() as port:
        with redis_instrumented(cap.provider):
            redis = _redis(port, 0.05)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(_pipeline(redis), timeout=0.05)
            await redis.aclose()
    (span,) = [s for s in cap.spans() if s.attributes.get("db.system") == "redis"]
    assert span.status.status_code == StatusCode.UNSET
    assert not span.events


async def test_call_with_timeout_marks_redis_span(span_capture) -> None:
    cap = _cap(span_capture)
    async with silent_server() as port:
        with redis_instrumented(cap.provider):
            redis = _redis(port, 0.05)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            with pytest.raises(TimeoutError):
                await call_with_timeout(lambda: _pipeline(redis), 0.05)
            assert loop.time() - t0 < 0.07  # the limit decides, not the socket timeout
            await redis.aclose()
    (span,) = [s for s in cap.spans() if s.attributes.get("db.system") == "redis"]
    assert _timeout_marked(span)
    assert 40 <= (span.end_time - span.start_time) / 1e6 < 70


async def test_call_with_timeout_marks_httpx_span_and_passes_results(span_capture) -> None:
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    cap = _cap(span_capture)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/slow":
            await asyncio.sleep(5)
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    HTTPXClientInstrumentor.instrument_client(client, tracer_provider=cap.provider)
    resp = await call_with_timeout(lambda: client.get("http://x/fast"), 1.0)
    assert resp.status_code == 200
    with pytest.raises(TimeoutError):
        await call_with_timeout(lambda: client.get("http://x/slow"), 0.05)
    await client.aclose()
    spans = {s.attributes.get("url.full", s.attributes.get("http.url")): s for s in cap.spans()}
    assert spans["http://x/fast"].status.status_code == StatusCode.UNSET
    assert _timeout_marked(spans["http://x/slow"])


async def test_httpx_own_timeout_is_already_an_error(span_capture) -> None:
    """httpx timeouts raise an Exception, which the instrumentation records."""
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    cap = _cap(span_capture)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    HTTPXClientInstrumentor.instrument_client(client, tracer_provider=cap.provider)
    with pytest.raises(httpx.ReadTimeout):
        await client.get("http://x/classify")
    await client.aclose()
    (span,) = cap.spans()
    assert span.status.status_code == StatusCode.ERROR
    # Default (old) HTTP semconv mode sets no error.type; the exception event names
    # the timeout, which D-138 classifies as "timeout".
    types = [e.attributes.get("exception.type", "") for e in span.events if e.name == "exception"]
    assert any("timeout" in x.lower() for x in types), types


async def test_gateway_marks_redis_timeout_and_returns_503(span_capture) -> None:
    cap = _cap(span_capture)
    async with silent_server() as port:
        with redis_instrumented(cap.provider):
            settings = GatewaySettings(redis_host="127.0.0.1", redis_port=port,
                                       redis_timeout_s=0.05, checker_url="http://c",
                                       llm_url="http://l")  # fmt: skip
            http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
            app = create_app(settings, deps=GatewayDeps(redis=make_redis(settings), http=http),
                             provider=cap.provider)  # fmt: skip
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://gw") as c:
                resp = await c.post("/v1/chat", json={"client_id": "a", "prompt": "hi"})
    assert resp.status_code == 503
    (span,) = [s for s in cap.spans() if s.attributes.get("db.system") == "redis"]
    assert _timeout_marked(span)
