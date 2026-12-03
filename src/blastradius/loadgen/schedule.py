"""Seeded open-loop schedule: Poisson arrivals, client ids and prompts (D-075)."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass

from blastradius.loadgen.prompts import Prompt

N_CLIENTS = 50


@dataclass(frozen=True)
class PlannedRequest:
    index: int
    offset_s: float
    request_id: str
    client_id: str
    prompt_id: str
    prompt_label: str
    prompt: str


def request_id(seed: int, index: int) -> str:
    """Opaque, deterministic id; carries no run or fault information."""
    return hashlib.sha256(f"req:{seed}:{index}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Spike:
    """v0.2 decoy C3: rate x factor from start_s for duration_s (D-175)."""

    start_s: float
    duration_s: float
    factor: float


def build_schedule(
    seed: int,
    rate_rps: float,
    duration_s: float,
    prompts: list[Prompt],
    n_clients: int = N_CLIENTS,
    spike: Spike | None = None,
) -> list[PlannedRequest]:
    """With a spike, extra arrivals at rate x (factor - 1) are drawn from their own
    seeded stream and merged; without one the schedule is exactly as before."""
    if rate_rps <= 0 or duration_s <= 0:
        raise ValueError("rate and duration must be positive")
    if spike is not None:
        return _with_spike(seed, rate_rps, duration_s, prompts, n_clients, spike)
    rng = random.Random(f"schedule:{seed}")
    out: list[PlannedRequest] = []
    t = 0.0
    while True:
        t += rng.expovariate(rate_rps)
        if t >= duration_s:
            return out
        prompt = rng.choice(prompts)
        i = len(out)
        out.append(
            PlannedRequest(
                index=i,
                offset_s=t,
                request_id=request_id(seed, i),
                client_id=f"client-{rng.randrange(n_clients):02d}",
                prompt_id=prompt.prompt_id,
                prompt_label=prompt.label,
                prompt=prompt.text,
            )
        )


def _with_spike(
    seed: int,
    rate_rps: float,
    duration_s: float,
    prompts: list[Prompt],
    n_clients: int,
    spike: Spike,
) -> list[PlannedRequest]:
    if spike.factor < 1 or spike.duration_s <= 0 or spike.start_s < 0:
        raise ValueError("spike needs factor >= 1, positive duration, start >= 0")
    base = build_schedule(seed, rate_rps, duration_s, prompts, n_clients)
    rng = random.Random(f"spike:{seed}")
    extra: list[tuple[float, str, Prompt]] = []
    end = min(duration_s, spike.start_s + spike.duration_s)
    t = spike.start_s
    extra_rate = rate_rps * (spike.factor - 1)
    while extra_rate > 0:
        t += rng.expovariate(extra_rate)
        if t >= end:
            break
        extra.append((t, f"client-{rng.randrange(n_clients):02d}", rng.choice(prompts)))
    merged = [(r.offset_s, r.client_id, r) for r in base] + extra
    merged.sort(key=lambda x: x[0])
    out: list[PlannedRequest] = []
    for i, (offset, client, item) in enumerate(merged):
        prompt_id, label, text = (
            (item.prompt_id, item.prompt_label, item.prompt)
            if isinstance(item, PlannedRequest)
            else (item.prompt_id, item.label, item.text)
        )
        out.append(
            PlannedRequest(
                index=i,
                offset_s=offset,
                request_id=request_id(seed, i),
                client_id=client,
                prompt_id=prompt_id,
                prompt_label=label,
                prompt=text,
            )
        )
    return out
