"""gateway service: Redis counter, then checker, then (if allowed) mock_llm."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel
from redis.exceptions import RedisError

from blastradius.common import REQUEST_ID_HEADER
from blastradius.common.env import env_float, env_int, env_opt_str, env_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import call_with_timeout, instrument_fastapi
from blastradius.gateway.retry import backoff_s

SERVICE = "gateway"
REDIS_SOCKET_TIMEOUT_FACTOR = 1.5
RATE_LIMIT_KEY_TTL_S = 120


@dataclass
class GatewaySettings:
    port: int = 8000
    redis_host: str = "toxiproxy"
    redis_port: int = 16379
    redis_timeout_s: float = 0.05
    rate_limit_per_minute: int = 1000
    checker_url: str = "http://toxiproxy:18001"
    checker_timeout_s: float = 1.0
    llm_url: str = "http://toxiproxy:18002"
    llm_timeout_s: float = 5.0
    llm_max_retries: int = 2
    llm_backoff_base_s: float = 0.2
    llm_backoff_cap_s: float = 1.0
    llm_model: str = "mock-1"
    llm_max_tokens: int = 256
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> GatewaySettings:
        return cls(
            port=env_int("GATEWAY_PORT", 8000),
            redis_host=env_str("GATEWAY_REDIS_HOST", "toxiproxy"),
            redis_port=env_int("GATEWAY_REDIS_PORT", 16379),
            redis_timeout_s=env_float("GATEWAY_REDIS_TIMEOUT_S", 0.05),
            rate_limit_per_minute=env_int("GATEWAY_RATE_LIMIT_PER_MINUTE", 1000),
            checker_url=env_str("GATEWAY_CHECKER_URL", "http://toxiproxy:18001"),
            checker_timeout_s=env_float("GATEWAY_CHECKER_TIMEOUT_S", 1.0),
            llm_url=env_str("GATEWAY_LLM_URL", "http://toxiproxy:18002"),
            llm_timeout_s=env_float("GATEWAY_LLM_TIMEOUT_S", 5.0),
            llm_max_retries=env_int("GATEWAY_LLM_MAX_RETRIES", 2),
            llm_backoff_base_s=env_float("GATEWAY_LLM_BACKOFF_BASE_S", 0.2),
            llm_backoff_cap_s=env_float("GATEWAY_LLM_BACKOFF_CAP_S", 1.0),
            llm_model=env_str("GATEWAY_LLM_MODEL", "mock-1"),
            llm_max_tokens=env_int("GATEWAY_LLM_MAX_TOKENS", 256),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


@dataclass
class GatewayDeps:
    redis: Any  # redis.asyncio.Redis or a compatible fake
    http: httpx.AsyncClient


class ChatRequest(BaseModel):
    client_id: str
    prompt: str


def make_redis(settings: GatewaySettings) -> Any:
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

    # No client retries: one attempt per request, so Redis faults show up at once.
    return aioredis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        # Socket timeouts sit above the call limit, so call_with_timeout always
        # decides and marks the span (D-158); the limit itself is redis_timeout_s.
        socket_timeout=settings.redis_timeout_s * REDIS_SOCKET_TIMEOUT_FACTOR,
        socket_connect_timeout=settings.redis_timeout_s * REDIS_SOCKET_TIMEOUT_FACTOR,
        retry=Retry(NoBackoff(), 0),
        retry_on_timeout=False,
    )


def make_http() -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
    return httpx.AsyncClient(limits=limits)


def create_app(
    settings: GatewaySettings,
    deps: GatewayDeps | None = None,
    provider: TracerProvider | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    wall_clock: Callable[[], float] = time.time,
) -> FastAPI:
    tracer = (provider or trace.get_tracer_provider()).get_tracer("blastradius.gateway")
    holder: dict[str, GatewayDeps] = {}
    if deps is not None:
        holder["deps"] = deps

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if "deps" in holder:
            yield
            return
        http = make_http()
        if provider is not None:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

            HTTPXClientInstrumentor.instrument_client(http, tracer_provider=provider)
        holder["deps"] = GatewayDeps(redis=make_redis(settings), http=http)
        try:
            yield
        finally:
            await holder["deps"].http.aclose()
            await holder["deps"].redis.aclose()

    app = FastAPI(title="gateway", openapi_url=None, lifespan=lifespan)
    install_healthz(app)
    install_metrics(app, ServiceMetrics(SERVICE))

    async def count_request(client_id: str) -> int:
        redis = holder["deps"].redis
        key = f"rl:{client_id}:{int(wall_clock() // 60)}"

        async def run() -> int:
            async with redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, RATE_LIMIT_KEY_TTL_S)
                count, _ = await pipe.execute()
            return int(count)

        return await call_with_timeout(run, settings.redis_timeout_s)

    async def check(prompt: str, request_id: str) -> bool:
        """True if allowed. Any checker failure counts as blocked (fail closed)."""
        try:
            resp = await holder["deps"].http.post(
                settings.checker_url + "/classify",
                json={"prompt": prompt},
                headers={REQUEST_ID_HEADER: request_id},
                timeout=settings.checker_timeout_s,
            )
        except httpx.HTTPError:
            return False
        if resp.status_code != 200:
            return False
        try:
            return resp.json().get("verdict") == "allow"
        except ValueError:
            return False

    async def call_llm(prompt: str, request_id: str) -> dict | None:
        """The answer body, or None after a failure or the last 429."""
        body = {
            "model": settings.llm_model,
            "max_tokens": settings.llm_max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        with tracer.start_as_current_span("llm.call") as span:
            attempt = 0
            while True:
                span.set_attribute("llm.attempts", attempt + 1)
                try:
                    resp = await holder["deps"].http.post(
                        settings.llm_url + "/v1/messages",
                        json=body,
                        headers={REQUEST_ID_HEADER: request_id},
                        timeout=settings.llm_timeout_s,
                    )
                except httpx.HTTPError:
                    span.set_status(Status(StatusCode.ERROR))
                    return None
                if resp.status_code == 200:
                    try:
                        return resp.json()
                    except ValueError:
                        span.set_status(Status(StatusCode.ERROR))
                        return None
                if resp.status_code == 429 and attempt < settings.llm_max_retries:
                    await sleep(
                        backoff_s(
                            request_id,
                            attempt,
                            resp.headers.get("retry-after"),
                            base_s=settings.llm_backoff_base_s,
                            cap_s=settings.llm_backoff_cap_s,
                        )
                    )
                    attempt += 1
                    continue
                span.set_status(Status(StatusCode.ERROR))
                return None

    def reply(status: int, body: dict, request_id: str, decision: str) -> JSONResponse:
        trace.get_current_span().set_attribute("gateway.decision", decision)
        return JSONResponse(body, status_code=status, headers={REQUEST_ID_HEADER: request_id})

    @app.post("/v1/chat")
    async def chat(body: ChatRequest, request: Request) -> JSONResponse:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        # Lets the recorder match loadgen log lines to traces (completeness check).
        trace.get_current_span().set_attribute("gateway.request_id", request_id)

        try:
            count = await count_request(body.client_id)
        except (RedisError, OSError, TimeoutError):
            return reply(503, {"error": "unavailable"}, request_id, "error")
        if count > settings.rate_limit_per_minute:
            return reply(429, {"error": "rate_limited"}, request_id, "limited")

        if not await check(body.prompt, request_id):
            return reply(403, {"blocked": True}, request_id, "blocked")

        answer = await call_llm(body.prompt, request_id)
        if answer is None:
            return reply(502, {"error": "upstream"}, request_id, "error")
        text = "".join(
            block.get("text", "")
            for block in answer.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        return reply(200, {"answer": text, "usage": answer.get("usage", {})}, request_id, "allowed")

    if provider is not None:
        instrument_fastapi(app, provider)
    return app
