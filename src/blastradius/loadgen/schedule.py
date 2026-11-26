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


def build_schedule(
    seed: int,
    rate_rps: float,
    duration_s: float,
    prompts: list[Prompt],
    n_clients: int = N_CLIENTS,
) -> list[PlannedRequest]:
    if rate_rps <= 0 or duration_s <= 0:
        raise ValueError("rate and duration must be positive")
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
