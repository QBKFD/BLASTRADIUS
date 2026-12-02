"""v0.2 async audit worker (V02_DESIGN.md).

Reads the gateway's audit events from a Redis stream (consumer group), asks
mock_llm for a one-line summary, asks the retriever to index it, then acks the
message and stores the result. A message that fails stays pending and is retried
later; the worker's own pending messages are read again every
`pending_every_s`. Each message continues the request's trace (traceparent field),
so there is one trace per request.

Metrics: processed and failed message counters, pending count and the age of the
oldest pending message (XPENDING; updated only when Redis answers).

On SIGTERM the loop stops after the current message (decoy restart, D-175).

  python -m blastradius.v02.worker
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import Counter, Gauge
from pydantic import BaseModel, Field

from blastradius.common import REQUEST_ID_HEADER
from blastradius.common.env import env_float, env_int, env_opt_str, env_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import call_with_timeout
from blastradius.v02 import topology
from blastradius.v02.gateway import AUDIT_STREAM, REDIS_ERRORS, make_redis
from blastradius.v02.memory import Ballast

SERVICE = "worker"
GROUP = "workers"
RESULT_TTL_S = 600


@dataclass
class WorkerSettings:
    port: int = topology.SERVICE_PORTS["worker"]
    admin_port: int = topology.ADMIN_PORTS["worker"]
    consumer: str = "worker-1"
    redis_host: str = "toxiproxy"
    redis_port: int = topology.PROXIES["worker_redis"][0]
    redis_timeout_s: float = 0.5
    block_ms: int = 1000
    batch: int = 10
    pending_every_s: float = 10.0
    error_backoff_s: float = 1.0
    llm_url: str = topology.proxy_url("worker_llm")
    llm_timeout_s: float = 10.0
    llm_retries: int = 3
    retriever_url: str = topology.proxy_url("worker_retriever")
    retriever_timeout_s: float = 1.0
    retriever_retries: int = 2
    backoff_base_s: float = 0.5
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> WorkerSettings:
        d = cls()
        return cls(
            port=env_int("WORKER_PORT", d.port),
            admin_port=env_int("WORKER_ADMIN_PORT", d.admin_port),
            consumer=env_str("WORKER_CONSUMER", d.consumer),
            redis_host=env_str("WORKER_REDIS_HOST", d.redis_host),
            redis_port=env_int("WORKER_REDIS_PORT", d.redis_port),
            redis_timeout_s=env_float("WORKER_REDIS_TIMEOUT_S", d.redis_timeout_s),
            llm_url=env_str("WORKER_LLM_URL", d.llm_url),
            retriever_url=env_str("WORKER_RETRIEVER_URL", d.retriever_url),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


def _s(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def decode_fields(fields: dict) -> dict[str, str]:
    return {_s(k): _s(v) for k, v in fields.items()}


class WorkerMetrics:
    def __init__(self, metrics: ServiceMetrics) -> None:
        reg = metrics.registry
        self.messages = Counter(
            "worker_messages_total", "Audit messages handled.", ["result"], registry=reg
        )
        self.pending = Gauge("worker_queue_pending", "Pending audit messages.", registry=reg)
        self.oldest_age = Gauge(
            "worker_queue_oldest_pending_age_seconds",
            "Age of the oldest pending audit message.",
            registry=reg,
        )


class Worker:
    def __init__(
        self,
        settings: WorkerSettings,
        redis: Any,
        http: httpx.AsyncClient,
        metrics: WorkerMetrics,
        tracer: trace.Tracer,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.redis = redis
        self.http = http
        self.m = metrics
        self.tracer = tracer
        self.sleep = sleep
        self.clock = clock
        self.stopping = asyncio.Event()
        self.last_pending_read = 0.0

    async def _redis(self, make_call: Callable[[], Awaitable[Any]]) -> Any:
        return await call_with_timeout(make_call, self.s.redis_timeout_s)

    async def ensure_group(self) -> None:
        try:
            await self._redis(
                lambda: self.redis.xgroup_create(AUDIT_STREAM, GROUP, id="0", mkstream=True)
            )
        except REDIS_ERRORS as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def _post(self, url: str, body: dict, timeout: float, retries: int, rid: str) -> bool:
        for attempt in range(retries + 1):
            try:
                resp = await self.http.post(
                    url, json=body, timeout=timeout, headers={REQUEST_ID_HEADER: rid}
                )
            except httpx.HTTPError:
                resp = None
            if resp is not None and resp.status_code == 200:
                return True
            if resp is not None and resp.status_code not in (429, 500, 502, 503, 504):
                return False
            if attempt < retries:
                await self.sleep(self.s.backoff_base_s * 2**attempt)
        return False

    async def process(self, msg_id: Any, raw_fields: dict) -> bool:
        fields = decode_fields(raw_fields)
        ctx = propagate.extract(fields)
        rid = fields.get("request_id", "")
        with self.tracer.start_as_current_span(
            "audit process", context=ctx, kind=SpanKind.CONSUMER
        ) as span:
            span.set_attribute("worker.request_id", rid)
            summary_req = {
                "model": "mock-1",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Summarise: " + fields.get("answer", "")}],
            }
            ok = await self._post(
                self.s.llm_url + "/v1/messages",
                summary_req,
                self.s.llm_timeout_s,
                self.s.llm_retries,
                rid,
            ) and await self._post(
                self.s.retriever_url + "/index",
                {"id": rid, "text": fields.get("prompt", "")},
                self.s.retriever_timeout_s,
                self.s.retriever_retries,
                rid,
            )
            if ok:
                try:
                    await self._redis(lambda: self.redis.xack(AUDIT_STREAM, GROUP, msg_id))
                    await self._redis(
                        lambda: self.redis.set("audit:" + rid, "done", ex=RESULT_TTL_S)
                    )
                except REDIS_ERRORS:
                    ok = False
            if not ok:
                span.set_status(Status(StatusCode.ERROR))
            self.m.messages.labels(result="processed" if ok else "failed").inc()
            return ok

    async def update_pending(self) -> None:
        try:
            summary = await self._redis(lambda: self.redis.xpending(AUDIT_STREAM, GROUP))
        except REDIS_ERRORS:
            return
        count = int(summary.get("pending", 0) or 0)
        self.m.pending.set(count)
        oldest = summary.get("min")
        if count and oldest:
            ms = int(_s(oldest).split("-", 1)[0])
            self.m.oldest_age.set(max(0.0, self.clock() - ms / 1000.0))
        else:
            self.m.oldest_age.set(0.0)

    async def read_once(self) -> int:
        """One read: own pending messages every pending_every_s, else new ones."""
        now = self.clock()
        start_id = ">"
        if now - self.last_pending_read >= self.s.pending_every_s:
            start_id = "0"
            self.last_pending_read = now
        timeout = self.s.redis_timeout_s + self.s.block_ms / 1000.0
        result = await call_with_timeout(
            lambda: self.redis.xreadgroup(
                GROUP,
                self.s.consumer,
                {AUDIT_STREAM: start_id},
                count=self.s.batch,
                block=None if start_id == "0" else self.s.block_ms,
            ),
            timeout,
        )
        n = 0
        for _stream, messages in result or []:
            for msg_id, raw in messages:
                if self.stopping.is_set():
                    return n
                if raw:  # a pending entry whose message was trimmed has no fields
                    await self.process(msg_id, raw)
                    n += 1
        return n

    async def run(self) -> None:
        while not self.stopping.is_set():
            try:
                await self.ensure_group()
                await self.read_once()
                await self.update_pending()
            except REDIS_ERRORS:
                await self.sleep(self.s.error_backoff_s)


class BallastRequest(BaseModel):
    fraction: float = Field(gt=0, lt=1)
    ramp_s: float = Field(ge=0)


def create_apps(
    settings: WorkerSettings,
    redis: Any | None = None,
    http: httpx.AsyncClient | None = None,
    provider: TracerProvider | None = None,
    ballast: Ballast | None = None,
    start_loop: bool = True,
) -> tuple[FastAPI, FastAPI, dict]:
    metrics = ServiceMetrics(SERVICE)
    wm = WorkerMetrics(metrics)
    tracer = (provider or trace.get_tracer_provider()).get_tracer("blastradius.v02.worker")
    ballast = ballast or Ballast()
    holder: dict[str, Any] = {"metrics": wm, "ballast": ballast}

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        own_redis = redis is None
        own_http = http is None
        r = redis or make_redis(settings.redis_host, settings.redis_port, settings.redis_timeout_s)
        h = http
        if h is None:
            h = httpx.AsyncClient()
            if provider is not None:
                from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

                HTTPXClientInstrumentor.instrument_client(h, tracer_provider=provider)
        worker = Worker(settings, r, h, wm, tracer)
        holder["worker"] = worker
        task = asyncio.create_task(worker.run()) if start_loop else None
        try:
            yield
        finally:
            worker.stopping.set()
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(task, timeout=15.0)
            if own_http:
                await h.aclose()
            if own_redis:
                await r.aclose()

    app = FastAPI(title="worker", openapi_url=None, lifespan=lifespan)
    install_healthz(app)
    install_metrics(app, metrics)

    admin = FastAPI(title="worker admin", openapi_url=None)

    @admin.post("/admin/ballast")
    async def start_ballast(body: BallastRequest) -> dict:
        ballast.start(body.fraction, body.ramp_s)
        return ballast.describe()

    @admin.get("/admin/ballast")
    async def get_ballast() -> dict:
        return ballast.describe()

    @admin.post("/admin/reset")
    async def reset() -> dict:
        ballast.release()
        return ballast.describe()

    return app, admin, holder


def main() -> None:
    from blastradius.common.serve import run
    from blastradius.common.telemetry import setup_tracing

    settings = WorkerSettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    app, admin, _ = create_apps(settings, provider=provider)
    run(app, settings.port, admin, settings.admin_port)


if __name__ == "__main__":
    main()
