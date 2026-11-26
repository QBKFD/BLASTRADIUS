"""Capacity test (D-079) and the load rate rule (D-083).

Run inside the loadgen container against the gateway entry:
  docker compose -f deploy/compose.yaml exec loadgen \
      python -m blastradius.scripts.capacity --out /out/capacity.json
Latency is measured at the client (loadgen), through Toxiproxy. That is the gateway
latency plus one proxy hop.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path

from blastradius.loadgen import prompts as prompt_set
from blastradius.loadgen.runner import (
    http_sender,
    make_client,
    percentile,
    run_schedule,
)
from blastradius.loadgen.schedule import build_schedule

STEPS_RPS = (5, 10, 20, 40, 80)
STEP_DURATION_S = 60
LOAD_FRACTION = 0.5  # D-083


@dataclass
class StepResult:
    rate_rps: float
    requests: int
    p95_ms: float | None
    error_5xx_rate: float
    lag_p99_ms: float | None
    unanswered: int  # timeouts, connection errors, overflow


def step_result(rate: float, records: list) -> StepResult:
    answered = [r for r in records if r.status.isdigit()]
    latencies = [r.latency_ms for r in answered if r.latency_ms is not None]
    lags = [(r.sent_ts - r.planned_ts) * 1000.0 for r in records if r.sent_ts is not None]
    n = len(records)
    errors = sum(int(r.status) >= 500 for r in answered) + (n - len(answered))
    return StepResult(
        rate_rps=rate,
        requests=n,
        p95_ms=percentile(latencies, 95),
        error_5xx_rate=errors / n if n else 0.0,
        lag_p99_ms=percentile(lags, 99),
        unanswered=n - len(answered),
    )


def saturation_reasons(step: StepResult, base_p95_ms: float) -> list[str]:
    """Empty if the step is not saturated. Unanswered requests count as errors."""
    reasons = []
    if step.p95_ms is None or step.p95_ms > 2 * base_p95_ms:
        reasons.append("p95 above twice the 5 rps value")
    if step.error_5xx_rate > 0.01:
        reasons.append("5xx or unanswered above 1%")
    if step.lag_p99_ms is None or step.lag_p99_ms > 50:
        reasons.append("loadgen p99 lag above 50 ms")
    return reasons


def saturation_rate(steps: list[StepResult]) -> float | None:
    """Lowest step rate that meets a saturation condition; None if none does."""
    base = steps[0].p95_ms
    if base is None:
        raise ValueError("no latency at the first step")
    for step in steps:
        if saturation_reasons(step, base):
            return step.rate_rps
    return None


def load_rate(saturation_rps: float) -> int:
    """50% of the saturation rate, rounded down to whole requests per second."""
    return math.floor(saturation_rps * LOAD_FRACTION)


async def run(target: str, seed: int, prompts_path: Path) -> dict:
    prompts = prompt_set.load(prompts_path)
    steps: list[StepResult] = []
    async with make_client() as client:
        for i, rate in enumerate(STEPS_RPS):
            schedule = build_schedule(seed + i, rate, STEP_DURATION_S, prompts)
            records = await run_schedule(schedule, http_sender(client, target))
            steps.append(step_result(rate, records))
    sat = saturation_rate(steps)
    base = steps[0].p95_ms or 0.0
    return {
        "steps": [asdict(s) | {"saturated_by": saturation_reasons(s, base)} for s in steps],
        "saturation_rps": sat,
        "load_rps": None if sat is None else load_rate(sat),
        "note": None if sat is not None else "no step saturated; owner decides the rate",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Step-load capacity test.")
    parser.add_argument("--target", default="http://toxiproxy:18080/v1/chat")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--prompts", type=Path, default=Path("data/prompts.jsonl"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(run(args.target, args.seed, args.prompts))
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
