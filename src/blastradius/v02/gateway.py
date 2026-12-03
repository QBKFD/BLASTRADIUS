"""v0.2 gateway (V02_DESIGN.md): Redis counter (fail open), checker (fail closed),
mock_llm (retries on 429 and one on 503), then an audit event on a Redis stream.

Its checker timeout comes from a config file reloaded through the admin port, so
the gateway fault G15 is a config change (D-175).

  python -m blastradius.v02.gateway
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel
from redis.exceptions import RedisError

from blastradius.common import REQUEST_ID_HEADER
from blastradius.common.env import env_float, env_int, env_opt_str, env_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import call_with_timeout, instrument_fastapi
from blastradius.gateway.app import make_http
from blastradius.gateway.retry import backoff_s
from blastradius.v02 import topology

SERVICE = "gateway"
REDIS_SOCKET_TIMEOUT_FACTOR = 1.5
RATE_LIMIT_KEY_TTL_S = 120
AUDIT_STREAM = "audit"
AUDIT_MAXLEN = 10_000  # approximate trim, bounds Redis memory


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class GatewayConfig:
    """The reloadable part of the gateway's settings (fault G15)."""

    version: str
    checker_timeout_s: float


def parse_config(raw: bytes) -> GatewayConfig:
    try:
        data = yaml.safe_load(raw)
        cfg = GatewayConfig(str(data["version"]), float(data["checker_timeout_s"]))
    except (yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"invalid gateway config: {exc}") from exc
    if cfg.checker_timeout_s <= 0:
        raise ConfigError("checker_timeout_s must be positive")
    return cfg


def load_config(path: Path) -> tuple[GatewayConfig, str]:
    raw = path.read_bytes()
    return parse_config(raw), hashlib.sha256(raw).hexdigest()


@dataclass
class GatewaySettings:
    port: int = 8000
    admin_port: int = topology.ADMIN_PORTS["gateway"]
    config_path: str = "/etc/gateway/gateway.yaml"
    redis_host: str = "toxiproxy"
    redis_port: int = topology.PROXIES["gw_redis"][0]
    redis_timeout_s: float = 0.2  # D-117
    rate_limit_per_minute: int = 1000
    checker_url: str = topology.proxy_url("gw_checker")
    llm_url: str = topology.proxy_url("gw_llm")
    llm_timeout_s: float = 5.0
    llm_max_retries_429: int = 2
    llm_max_retries_503: int = 1
    llm_backoff_base_s: float = 0.2
    llm_backoff_cap_s: float = 1.0
    llm_model: str = "mock-1"
    llm_max_tokens: int = 256
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> GatewaySettings:
        d = cls()
        return cls(
            port=env_int("GATEWAY_PORT", d.port),
            admin_port=env_int("GATEWAY_ADMIN_PORT", d.admin_port),
            config_path=env_str("GATEWAY_CONFIG_PATH", d.config_path),
            redis_host=env_str("GATEWAY_REDIS_HOST", d.redis_host),
            redis_port=env_int("GATEWAY_REDIS_PORT", d.redis_port),
            redis_timeout_s=env_float("GATEWAY_REDIS_TIMEOUT_S", d.redis_timeout_s),
            rate_limit_per_minute=env_int("GATEWAY_RATE_LIMIT_PER_MINUTE", 1000),
            checker_url=env_str("GATEWAY_CHECKER_URL", d.checker_url),
            llm_url=env_str("GATEWAY_LLM_URL", d.llm_url),
            llm_timeout_s=env_float("GATEWAY_LLM_TIMEOUT_S", d.llm_timeout_s),
            llm_max_retries_429=env_int("GATEWAY_LLM_MAX_RETRIES_429", d.llm_max_retries_429),
            llm_max_retries_503=env_int("GATEWAY_LLM_MAX_RETRIES_503", d.llm_max_retries_503),
            llm_backoff_base_s=env_float("GATEWAY_LLM_BACKOFF_BASE_S", d.llm_backoff_base_s),
            llm_backoff_cap_s=env_float("GATEWAY_LLM_BACKOFF_CAP_S", d.llm_backoff_cap_s),
            llm_model=env_str("GATEWAY_LLM_MODEL", d.llm_model),
            llm_max_tokens=env_int("GATEWAY_LLM_MAX_TOKENS", d.llm_max_tokens),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


def make_redis(host: str, port: int, timeout_s: float) -> Any:
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

    # As v0.1: no client retries; socket timeouts above the call limit, so
    # call_with_timeout decides and marks the span (D-158).
    return aioredis.Redis(
        host=host,
        port=port,
        socket_timeout=timeout_s * REDIS_SOCKET_TIMEOUT_FACTOR,
        socket_connect_timeout=timeout_s * REDIS_SOCKET_TIMEOUT_FACTOR,
        retry=Retry(NoBackoff(), 0),
        retry_on_timeout=False,
    )


@dataclass
class GatewayDeps:
    redis: Any
    http: httpx.AsyncClient


class ChatRequest(BaseModel):
    client_id: str
    prompt: str


class GatewayState:
    def __init__(self, settings: GatewaySettings) -> None:
        self.path = Path(settings.config_path)
        self.config, self.config_sha256 = load_config(self.path)

    def reload(self) -> None:
        """Re-read the config file. On error the loaded config stays."""
        self.config, self.config_sha256 = load_config(self.path)


REDIS_ERRORS = (RedisError, OSError, TimeoutError)


def create_apps(
    settings: GatewaySettings,
    deps: GatewayDeps | None = None,
    provider: TracerProvider | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    wall_clock: Callable[[], float] = time.time,
) -> tuple[FastAPI, FastAPI, GatewayState]:
    tracer = (provider or trace.get_tracer_provider()).get_tracer("blastradius.v02.gateway")
    state = GatewayState(settings)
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
        redis = make_redis(settings.redis_host, settings.redis_port, settings.redis_timeout_s)
        holder["deps"] = GatewayDeps(redis=redis, http=http)
        try:
            yield
        finally:
            await holder["deps"].http.aclose()
            await holder["deps"].redis.aclose()

    app = FastAPI(title="gateway v0.2", openapi_url=None, lifespan=lifespan)
    install_healthz(app)
    install_metrics(app, ServiceMetrics(SERVICE))

    async def count_request(client_id: str) -> int | None:
        """The client's count this minute, or None when Redis fails (fail open)."""
        redis = holder["deps"].redis
        key = f"rl:{client_id}:{int(wall_clock() // 60)}"

        async def run() -> int:
            async with redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, RATE_LIMIT_KEY_TTL_S)
                count, _ = await pipe.execute()
            return int(count)

        try:
            return await call_with_timeout(run, settings.redis_timeout_s)
        except REDIS_ERRORS:
            return None

    async def check(prompt: str, request_id: str) -> bool:
        """True if allowed. Any checker failure counts as blocked (fail closed)."""
        try:
            resp = await holder["deps"].http.post(
                settings.checker_url + "/classify",
                json={"prompt": prompt},
                headers={REQUEST_ID_HEADER: request_id},
                timeout=state.config.checker_timeout_s,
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
        body = {
            "model": settings.llm_model,
            "max_tokens": settings.llm_max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        with tracer.start_as_current_span("llm.call") as span:
            tries_429 = tries_503 = 0
            while True:
                span.set_attribute("llm.attempts", tries_429 + tries_503 + 1)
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
                if resp.status_code == 429 and tries_429 < settings.llm_max_retries_429:
                    await sleep(
                        backoff_s(
                            request_id,
                            tries_429,
                            resp.headers.get("retry-after"),
                            base_s=settings.llm_backoff_base_s,
                            cap_s=settings.llm_backoff_cap_s,
                        )
                    )
                    tries_429 += 1
                    continue
                if resp.status_code == 503 and tries_503 < settings.llm_max_retries_503:
                    tries_503 += 1
                    continue
                span.set_status(Status(StatusCode.ERROR))
                return None

    async def publish_audit(request_id: str, prompt: str, answer: str) -> bool:
        """Audit event for the worker. A failure is recorded on the span and the
        request continues. The worker continues this trace (traceparent field)."""
        redis = holder["deps"].redis
        with tracer.start_as_current_span("audit publish", kind=SpanKind.PRODUCER) as span:
            fields = {"request_id": request_id, "prompt": prompt, "answer": answer}
            carrier: dict[str, str] = {}
            propagate.inject(carrier)
            fields.update(carrier)

            async def run() -> Any:
                return await redis.xadd(AUDIT_STREAM, fields, maxlen=AUDIT_MAXLEN, approximate=True)

            try:
                await call_with_timeout(run, settings.redis_timeout_s)
            except REDIS_ERRORS as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR))
                return False
            return True

    def reply(status: int, body: dict, request_id: str, decision: str) -> JSONResponse:
        trace.get_current_span().set_attribute("gateway.decision", decision)
        return JSONResponse(body, status_code=status, headers={REQUEST_ID_HEADER: request_id})

    @app.post("/v1/chat")
    async def chat(body: ChatRequest, request: Request) -> JSONResponse:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        span = trace.get_current_span()
        span.set_attribute("gateway.request_id", request_id)

        count = await count_request(body.client_id)
        if count is None:
            span.set_attribute("gateway.rate_limit", "fail_open")
        elif count > settings.rate_limit_per_minute:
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
        await publish_audit(request_id, body.prompt, text)
        return reply(200, {"answer": text, "usage": answer.get("usage", {})}, request_id, "allowed")

    if provider is not None:
        instrument_fastapi(app, provider)

    admin = FastAPI(title="gateway admin", openapi_url=None)

    @admin.post("/admin/reload")
    async def reload() -> JSONResponse:
        try:
            state.reload()
        except (OSError, ConfigError) as exc:
            return JSONResponse(
                {"reloaded": False, "error": str(exc), "config_sha256": state.config_sha256},
                status_code=500,
            )
        return JSONResponse({"reloaded": True, "config_sha256": state.config_sha256})

    @admin.get("/admin/config")
    async def config() -> dict:
        return {
            "config_path": str(state.path),
            "config_sha256": state.config_sha256,
            "version": state.config.version,
            "checker_timeout_s": state.config.checker_timeout_s,
        }

    return app, admin, state


def main() -> None:
    from blastradius.common.serve import run
    from blastradius.common.telemetry import setup_tracing

    settings = GatewaySettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    app, admin, _ = create_apps(settings, provider=provider)
    run(app, settings.port, admin, settings.admin_port)


if __name__ == "__main__":
    main()
