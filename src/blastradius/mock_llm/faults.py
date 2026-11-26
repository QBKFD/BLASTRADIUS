"""Fault modes set through the admin port."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from blastradius.mock_llm.model import unit_draw


class NoFault(BaseModel):
    mode: Literal["none"] = "none"


class ErrorFault(BaseModel):
    mode: Literal["error"]
    status: int = Field(ge=400, le=599)
    rate: float = Field(ge=0.0, le=1.0)


class RateLimitFault(BaseModel):
    mode: Literal["rate_limit"]
    rps: float = Field(gt=0.0)
    retry_after_s: int = Field(ge=0)


class LatencyFault(BaseModel):
    mode: Literal["latency"]
    extra_ms: int = Field(ge=0)


FaultMode = Annotated[
    NoFault | ErrorFault | RateLimitFault | LatencyFault, Field(discriminator="mode")
]
FAULT_ADAPTER: TypeAdapter[FaultMode] = TypeAdapter(FaultMode)


class TokenBucket:
    """Refills at `rps` tokens per second; capacity is one second of tokens (min 1)."""

    def __init__(self, rps: float, now: float) -> None:
        self.rps = rps
        self.capacity = max(1.0, rps)
        self.tokens = self.capacity
        self.last = now

    def take(self, now: float) -> bool:
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rps)
        self.last = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


@dataclass(frozen=True)
class Decision:
    kind: Literal["ok", "error", "rate_limited"]
    status: int = 200
    retry_after_s: int | None = None
    extra_s: float = 0.0


class FaultState:
    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.mode: NoFault | ErrorFault | RateLimitFault | LatencyFault = NoFault()
        self.bucket: TokenBucket | None = None

    def set(self, mode: NoFault | ErrorFault | RateLimitFault | LatencyFault) -> None:
        self.mode = mode
        self.bucket = TokenBucket(mode.rps, self.clock()) if mode.mode == "rate_limit" else None

    def reset(self) -> None:
        self.set(NoFault())

    def decide(self, request_id: str) -> Decision:
        mode = self.mode
        if mode.mode == "error":
            if unit_draw("error", request_id) < mode.rate:
                return Decision("error", status=mode.status)
        elif mode.mode == "rate_limit":
            assert self.bucket is not None
            if not self.bucket.take(self.clock()):
                return Decision("rate_limited", status=429, retry_after_s=mode.retry_after_s)
        elif mode.mode == "latency":
            return Decision("ok", extra_s=mode.extra_ms / 1000.0)
        return Decision("ok")
