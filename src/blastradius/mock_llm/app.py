"""mock_llm service and its admin app."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from pydantic import BaseModel, Field, ValidationError

from blastradius.common import REQUEST_ID_HEADER
from blastradius.common.env import env_float, env_int, env_opt_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import instrument_fastapi
from blastradius.mock_llm import model
from blastradius.mock_llm.faults import FAULT_ADAPTER, FaultState

SERVICE = "mock_llm"

ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    529: "overloaded_error",
}


def error_type(status: int) -> str:
    if status in ERROR_TYPES:
        return ERROR_TYPES[status]
    return "api_error" if status >= 500 else "invalid_request_error"


def error_response(
    status: int, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = {"type": "error", "error": {"type": error_type(status), "message": message}}
    return JSONResponse(body, status_code=status, headers=headers)


@dataclass
class MockLlmSettings:
    port: int = 8002
    admin_port: int = 19003
    latency_seed: int = 0
    latency_median_s: float = 0.3
    latency_sigma: float = 0.5
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> MockLlmSettings:
        return cls(
            port=env_int("MOCK_LLM_PORT", 8002),
            admin_port=env_int("MOCK_LLM_ADMIN_PORT", 19003),
            latency_seed=env_int("MOCK_LLM_LATENCY_SEED", 0),
            latency_median_s=env_float("MOCK_LLM_LATENCY_MEDIAN_S", 0.3),
            latency_sigma=env_float("MOCK_LLM_LATENCY_SIGMA", 0.5),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


class TextBlock(BaseModel):
    type: Literal["text"]
    text: str


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str | list[TextBlock]

    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(b.text for b in self.content)


class MessagesRequest(BaseModel):
    model: str = Field(min_length=1)
    max_tokens: int = Field(ge=1)
    messages: list[Message] = Field(min_length=1)


def create_apps(
    settings: MockLlmSettings,
    provider: TracerProvider | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[FastAPI, FastAPI, FaultState]:
    state = FaultState(clock)
    metrics = ServiceMetrics(SERVICE)

    app = FastAPI(title="mock_llm", openapi_url=None)
    install_healthz(app)
    install_metrics(app, metrics)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(400, f"invalid request: {exc.errors()[0].get('msg', '')}")

    @app.post("/v1/messages")
    async def messages(body: MessagesRequest, request: Request) -> JSONResponse:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        headers = {"request-id": request_id}
        decision = state.decide(request_id)
        if decision.kind == "error":
            return error_response(decision.status, "injected error", headers)
        if decision.kind == "rate_limited":
            headers["retry-after"] = str(decision.retry_after_s)
            return error_response(429, "rate limit exceeded", headers)

        delay = model.latency_s(
            settings.latency_seed, request_id, settings.latency_median_s, settings.latency_sigma
        )
        await sleep(delay + decision.extra_s)
        text, out_tokens, stop_reason = model.answer(request_id, body.max_tokens)
        trace.get_current_span().set_attribute("llm.output_tokens", out_tokens)
        payload = {
            "id": model.message_id(request_id),
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "model": body.model,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": model.input_tokens([m.text() for m in body.messages]),
                "output_tokens": out_tokens,
            },
        }
        return JSONResponse(payload, headers=headers)

    if provider is not None:
        instrument_fastapi(app, provider)

    admin = FastAPI(title="mock_llm admin", openapi_url=None)

    @admin.post("/admin/fault")
    async def set_fault(request: Request) -> JSONResponse:
        try:
            mode = FAULT_ADAPTER.validate_python(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        state.set(mode)
        return JSONResponse(mode.model_dump())

    @admin.get("/admin/fault")
    async def get_fault() -> dict:
        return state.mode.model_dump()

    @admin.post("/admin/reset")
    async def reset() -> dict:
        state.reset()
        return state.mode.model_dump()

    return app, admin, state
