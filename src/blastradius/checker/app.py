"""checker service and its admin app."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from pydantic import BaseModel

from blastradius.checker import scoring
from blastradius.common.env import env_int, env_opt_str, env_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import instrument_fastapi

SERVICE = "checker"


@dataclass
class CheckerSettings:
    port: int = 8001
    admin_port: int = 19002
    policy_path: str = "/etc/checker/policy.yaml"
    cpu_iterations: int = 20000
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> CheckerSettings:
        return cls(
            port=env_int("CHECKER_PORT", 8001),
            admin_port=env_int("CHECKER_ADMIN_PORT", 19002),
            policy_path=env_str("CHECKER_POLICY_PATH", "/etc/checker/policy.yaml"),
            cpu_iterations=env_int("CHECKER_CPU_ITERATIONS", 20000),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


class CheckerState:
    def __init__(self, settings: CheckerSettings) -> None:
        self.settings = settings
        self.path = Path(settings.policy_path)
        self.policy, self.policy_sha256 = scoring.load_policy(self.path)

    def reload(self) -> None:
        """Re-read the policy file. On error the loaded policy stays."""
        self.policy, self.policy_sha256 = scoring.load_policy(self.path)


class ClassifyRequest(BaseModel):
    prompt: str


def create_apps(
    settings: CheckerSettings,
    provider: TracerProvider | None = None,
    metrics: ServiceMetrics | None = None,
) -> tuple[FastAPI, FastAPI, CheckerState]:
    state = CheckerState(settings)
    metrics = metrics or ServiceMetrics(SERVICE)
    verdicts = _verdict_counter(metrics)

    app = FastAPI(title="checker", openapi_url=None)
    install_healthz(app)
    install_metrics(app, metrics)

    # async on purpose: the CPU work runs on the event loop, so requests are served
    # one at a time and CPU pressure shows up as queueing (MORNING_REPORT.md).
    @app.post("/classify")
    async def classify(body: ClassifyRequest) -> dict:
        scoring.cpu_work(body.prompt, state.settings.cpu_iterations)
        policy = state.policy
        prompt_score = scoring.score(body.prompt, policy)
        result = scoring.verdict(prompt_score, policy)
        verdicts.labels(verdict=result).inc()
        span = trace.get_current_span()
        span.set_attribute("checker.verdict", result)
        span.set_attribute("checker.score", round(prompt_score, 6))
        return {"verdict": result, "score": round(prompt_score, 6)}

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
            "cpu_iterations": state.settings.cpu_iterations,
        }

    return app, admin, state


def _verdict_counter(metrics: ServiceMetrics):
    from prometheus_client import Counter

    return Counter(
        "checker_verdicts_total",
        "Checker verdicts.",
        ["verdict"],
        registry=metrics.registry,
    )
