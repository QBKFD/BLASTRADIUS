"""v0.2 checker: keyword score plus a similarity term from the retriever
(V02_DESIGN.md).

score = keyword weights + hash term (as v0.1) + similarity_weight x similarity,
where the similarity term counts only at or above similarity_min. If the
retriever call fails after one retry (300 ms each), the checker falls back to the
keyword score and marks the span `checker.degraded = true`. The fallback is not a
metric label (D-069 style: outgoing call outcomes only in spans).

Admin fault mode for G12: errors on a share of requests in on/off cycles; the
cycle start time is returned, so the injector records each on-period.

  python -m blastradius.v02.checker
"""

from __future__ import annotations

import contextlib
import hashlib
import random
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from pydantic import BaseModel, Field

from blastradius.checker import scoring
from blastradius.common.env import env_float, env_int, env_opt_str, env_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import instrument_fastapi
from blastradius.v02 import topology

SERVICE = "checker"


@dataclass(frozen=True)
class PolicyV2:
    version: str
    threshold: float
    keywords: dict[str, float]
    similarity_weight: float
    similarity_min: float

    def keyword_policy(self) -> scoring.Policy:
        return scoring.Policy(self.version, self.threshold, self.keywords)


def parse_policy(raw: bytes) -> PolicyV2:
    base = scoring.parse_policy(raw)
    try:
        data = yaml.safe_load(raw)
        weight = float(data["similarity_weight"])
        minimum = float(data["similarity_min"])
    except (KeyError, TypeError, ValueError) as exc:
        raise scoring.PolicyError(f"invalid policy: {exc}") from exc
    return PolicyV2(base.version, base.threshold, base.keywords, weight, minimum)


def load_policy(path: Path) -> tuple[PolicyV2, str]:
    raw = path.read_bytes()
    return parse_policy(raw), hashlib.sha256(raw).hexdigest()


def score(prompt: str, similarity: float | None, policy: PolicyV2) -> float:
    """Total score; similarity None means the retriever was not reached."""
    s = scoring.score(prompt, policy.keyword_policy())
    if similarity is not None and similarity >= policy.similarity_min:
        s += policy.similarity_weight * similarity
    return s


class ErrorCycle(BaseModel):
    """G12: `rate` of requests fail with `status` during each on-period."""

    mode: str = Field(pattern="^error$")
    status: int = Field(ge=500, le=599)
    rate: float = Field(ge=0.0, le=1.0)
    on_s: float = Field(gt=0)
    off_s: float = Field(ge=0)
    cycles: int = Field(ge=1)


class FaultState:
    def __init__(self, clock: Callable[[], float], seed: int = 0) -> None:
        self.clock = clock
        self.rng = random.Random(seed)
        self.mode: ErrorCycle | None = None
        self.started_at: float | None = None

    def set(self, mode: ErrorCycle) -> None:
        self.mode = mode
        self.started_at = self.clock()

    def reset(self) -> None:
        self.mode = None
        self.started_at = None

    def on_periods(self) -> list[tuple[float, float]]:
        if self.mode is None or self.started_at is None:
            return []
        m, t0 = self.mode, self.started_at
        period = m.on_s + m.off_s
        return [(t0 + i * period, t0 + i * period + m.on_s) for i in range(m.cycles)]

    def failing_status(self) -> int | None:
        """Status to return for this request, or None to serve it."""
        if self.mode is None:
            return None
        now = self.clock()
        if any(a <= now < b for a, b in self.on_periods()) and self.rng.random() < self.mode.rate:
            return self.mode.status
        return None

    def describe(self) -> dict:
        if self.mode is None:
            return {"mode": "none"}
        return {
            **self.mode.model_dump(),
            "started_at": self.started_at,
            "on_periods": self.on_periods(),
        }


@dataclass
class CheckerSettings:
    port: int = topology.SERVICE_PORTS["checker"]
    admin_port: int = topology.ADMIN_PORTS["checker"]
    policy_path: str = "/etc/checker/policy.yaml"
    cpu_iterations: int = 4000  # D-106
    retriever_url: str = topology.proxy_url("checker_retriever")
    retriever_timeout_s: float = 0.3
    retriever_retries: int = 1
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> CheckerSettings:
        d = cls()
        return cls(
            port=env_int("CHECKER_PORT", d.port),
            admin_port=env_int("CHECKER_ADMIN_PORT", d.admin_port),
            policy_path=env_str("CHECKER_POLICY_PATH", d.policy_path),
            cpu_iterations=env_int("CHECKER_CPU_ITERATIONS", d.cpu_iterations),
            retriever_url=env_str("CHECKER_RETRIEVER_URL", d.retriever_url),
            retriever_timeout_s=env_float("CHECKER_RETRIEVER_TIMEOUT_S", d.retriever_timeout_s),
            retriever_retries=env_int("CHECKER_RETRIEVER_RETRIES", d.retriever_retries),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


class CheckerState:
    def __init__(self, settings: CheckerSettings, clock: Callable[[], float]) -> None:
        self.settings = settings
        self.path = Path(settings.policy_path)
        self.policy, self.policy_sha256 = load_policy(self.path)
        self.fault = FaultState(clock)

    def reload(self) -> None:
        self.policy, self.policy_sha256 = load_policy(self.path)


class ClassifyRequest(BaseModel):
    prompt: str


def create_apps(
    settings: CheckerSettings,
    http: httpx.AsyncClient | None = None,
    provider: TracerProvider | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[FastAPI, FastAPI, CheckerState]:
    state = CheckerState(settings, clock)
    metrics = ServiceMetrics(SERVICE)
    from prometheus_client import Counter

    verdicts = Counter(
        "checker_verdicts_total", "Checker verdicts.", ["verdict"], registry=metrics.registry
    )
    holder: dict[str, Any] = {}
    if http is not None:
        holder["http"] = http

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if "http" in holder:
            yield
            return
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50)
        )
        if provider is not None:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

            HTTPXClientInstrumentor.instrument_client(client, tracer_provider=provider)
        holder["http"] = client
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(title="checker v0.2", openapi_url=None, lifespan=lifespan)
    install_healthz(app)
    install_metrics(app, metrics)

    async def similarity(prompt: str) -> float | None:
        for _ in range(settings.retriever_retries + 1):
            try:
                resp = await holder["http"].post(
                    settings.retriever_url + "/search",
                    json={"text": prompt},
                    timeout=settings.retriever_timeout_s,
                )
            except httpx.HTTPError:
                continue
            if resp.status_code == 200:
                try:
                    return float(resp.json()["similarity"])
                except (ValueError, KeyError, TypeError):
                    return None
        return None

    @app.post("/classify")
    async def classify(body: ClassifyRequest) -> JSONResponse:
        status = state.fault.failing_status()
        if status is not None:
            return JSONResponse({"error": "internal"}, status_code=status)
        scoring.cpu_work(body.prompt, settings.cpu_iterations)
        sim = await similarity(body.prompt)
        policy = state.policy
        total = score(body.prompt, sim, policy)
        result = "block" if total >= policy.threshold else "allow"
        verdicts.labels(verdict=result).inc()
        span = trace.get_current_span()
        span.set_attribute("checker.verdict", result)
        span.set_attribute("checker.score", round(total, 6))
        span.set_attribute("checker.degraded", sim is None)
        return JSONResponse({"verdict": result, "score": round(total, 6)})

    if provider is not None:
        instrument_fastapi(app, provider)

    admin = FastAPI(title="checker admin", openapi_url=None)

    @admin.post("/admin/reload")
    async def reload() -> JSONResponse:
        try:
            state.reload()
        except (OSError, scoring.PolicyError) as exc:
            return JSONResponse(
                {"reloaded": False, "error": str(exc), "policy_sha256": state.policy_sha256},
                status_code=500,
            )
        return JSONResponse({"reloaded": True, "policy_sha256": state.policy_sha256})

    @admin.get("/admin/config")
    async def config() -> dict:
        return {
            "policy_path": str(state.path),
            "policy_sha256": state.policy_sha256,
            "policy_version": state.policy.version,
            "cpu_iterations": settings.cpu_iterations,
        }

    @admin.post("/admin/fault")
    async def set_fault(mode: ErrorCycle) -> dict:
        state.fault.set(mode)
        return state.fault.describe()

    @admin.get("/admin/fault")
    async def get_fault() -> dict:
        return state.fault.describe()

    @admin.post("/admin/reset")
    async def reset_fault() -> dict:
        state.fault.reset()
        return state.fault.describe()

    return app, admin, state


def main() -> None:
    from blastradius.common.serve import run
    from blastradius.common.telemetry import setup_tracing

    settings = CheckerSettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    app, admin, _ = create_apps(settings, provider=provider)
    run(app, settings.port, admin, settings.admin_port)


if __name__ == "__main__":
    main()
