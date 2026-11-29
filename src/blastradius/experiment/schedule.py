"""Run timeline (PLAN.md experiment protocol, D-029) and the seeded run order
(D-030). Run ids are random and carry no fault information (D-032)."""

from __future__ import annotations

import hashlib
import random
import secrets
from collections.abc import Callable
from dataclasses import dataclass

SETTLE_S = 30.0
BASELINE_S = 120.0
BASELINE_JITTER_S = 30.0
FAULT_S = 120.0
RECOVERY_S = 60.0
EXPORT_WAIT_S = 10.0
VERIFY_TIMEOUT_S = 10.0
# Budget for the revert to be confirmed when sizing the load generator run. A
# longer revert shortens the recorded recovery; the manifest says so.
REVERT_BUDGET_S = 30.0


@dataclass(frozen=True)
class PlannedRun:
    index: int
    run_id: str
    fault_id: str  # F1 to F6, or "control"
    load_seed: int
    baseline_extra_s: float
    label: str  # "debug", "dev" or "test"

    @property
    def pre_incident_s(self) -> float:
        """Load start to injection: settle plus baseline plus jitter."""
        return SETTLE_S + BASELINE_S + self.baseline_extra_s

    @property
    def loadgen_duration_s(self) -> float:
        return self.pre_incident_s + VERIFY_TIMEOUT_S + FAULT_S + REVERT_BUDGET_S + RECOVERY_S


def new_run_id() -> str:
    return "r_" + secrets.token_hex(8)


def load_seed(master_seed: int, index: int) -> int:
    """Per-run load generator seed, derived from the schedule seed (D-109)."""
    digest = hashlib.sha256(f"load:{master_seed}:{index}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


def build_schedule(
    seed: int,
    counts: dict[str, int],
    label: str,
    run_id: Callable[[], str] = new_run_id,
) -> list[PlannedRun]:
    """Faults and controls interleaved in a seeded random order. The order, load
    seeds and baseline jitter depend only on `seed` and `counts`; run ids do not."""
    rng = random.Random(f"schedule:{seed}")
    items = [fid for fid in sorted(counts) for _ in range(counts[fid])]
    rng.shuffle(items)
    return [
        PlannedRun(
            index=i,
            run_id=run_id(),
            fault_id=fid,
            load_seed=load_seed(seed, i),
            baseline_extra_s=rng.uniform(0.0, BASELINE_JITTER_S),
            label=label,
        )
        for i, fid in enumerate(items)
    ]


def fixed_order(seed: int, fault_ids: list[str], label: str) -> list[PlannedRun]:
    """One run per fault in the given order (debug runs); jitter and load seeds
    as in build_schedule."""
    rng = random.Random(f"schedule:{seed}")
    return [
        PlannedRun(
            index=i,
            run_id=new_run_id(),
            fault_id=fid,
            load_seed=load_seed(seed, i),
            baseline_extra_s=rng.uniform(0.0, BASELINE_JITTER_S),
            label=label,
        )
        for i, fid in enumerate(fault_ids)
    ]
