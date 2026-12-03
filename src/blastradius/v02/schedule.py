"""v0.2 run schedule: seeded blocks, resume, and the Coach backup pause (D-175, D-176).

Each block holds every scheduled condition once (13 of them, D-179) in a seeded order,
so a batch stopped at a block boundary leaves balanced classes (v0.1 stopped at
92 of 140 runs with unequal classes, D-172). The schedule, with its run ids, is
written once before the first run; `--resume` reads it back and runs the
indices not yet recorded in runs.jsonl, with the same seeds.
"""

from __future__ import annotations

import dataclasses
import json
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from blastradius.experiment.schedule import BASELINE_JITTER_S, PlannedRun, load_seed, new_run_id

# Counts (D-179): test 8 blocks of the 13 conditions plus 2 extra runs per control
# type (8 per fault, 10 per control type, 110 runs); dev 2 blocks plus 1 extra
# run per control type (2 per fault, 3 per control type, 29 runs).
PLANS = {
    "test": (8, {"C1": 2, "C2": 2, "C3": 2}),
    "dev": (2, {"C1": 1, "C2": 1, "C3": 1}),
}
DEV_SEEDS = range(30_000, 35_000)  # proposed in V02_DESIGN.md, step 3
TEST_SEEDS = range(35_000, 40_000)
FREEZE_TAG = "v0.2-freeze"


def build_block_schedule(
    seed: int,
    ids: Iterable[str],
    n_blocks: int,
    label: str,
    run_id: Callable[[], str] = new_run_id,
    extras: dict[str, int] | None = None,
) -> list[PlannedRun]:
    """Every block holds each id once; `extras` (extra runs per id) are dealt
    round-robin over the blocks, so block b gets extra items b, b + n, ... Order,
    load seeds and jitter depend only on the arguments."""
    ids = list(ids)
    if len(set(ids)) != len(ids) or not ids or n_blocks < 1:
        raise ValueError("need distinct ids and at least one block")
    extra_list = [i for i, n in sorted((extras or {}).items()) for _ in range(n)]
    if any(i not in ids for i in extra_list):
        raise ValueError("extras must be scheduled ids")
    order_rng = random.Random(f"blocks:{seed}")
    jitter_rng = random.Random(f"jitter:{seed}")
    runs = []
    for b in range(n_blocks):
        block = ids + extra_list[b::n_blocks]
        for fid in order_rng.sample(block, len(block)):
            i = len(runs)
            runs.append(
                PlannedRun(
                    index=i,
                    run_id=run_id(),
                    fault_id=fid,
                    load_seed=load_seed(seed, i),
                    baseline_extra_s=jitter_rng.uniform(0.0, BASELINE_JITTER_S),
                    label=label,
                )
            )
    return runs


def schedule_path(root: Path, seed: int) -> Path:
    return root / ".schedule" / f"seed-{seed}.json"


def write_schedule(runs: list[PlannedRun], root: Path, seed: int) -> Path:
    """Written once; refuses to overwrite (a new schedule would mean new run ids)."""
    path = schedule_path(root, seed)
    if path.exists():
        raise FileExistsError(f"{path} exists; use --resume")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([dataclasses.asdict(r) for r in runs], indent=1) + "\n")
    return path


def read_schedule(root: Path, seed: int) -> list[PlannedRun]:
    data = json.loads(schedule_path(root, seed).read_text())
    return [PlannedRun(**r) for r in data]


def check_same_plan(stored: list[PlannedRun], rebuilt: list[PlannedRun]) -> None:
    """The stored schedule must be the one these arguments produce (run ids aside)."""

    def key(r: PlannedRun) -> tuple:
        return (r.index, r.fault_id, r.load_seed, round(r.baseline_extra_s, 9), r.label)

    if [key(r) for r in stored] != [key(r) for r in rebuilt]:
        raise ValueError("stored schedule differs from the one these arguments give")


def done_indices(runs_jsonl: Path) -> set[int]:
    """Schedule indices with a recorded result (ok or not: no run is re-run on its
    outcome, design rule 6). Reset failures are not results."""
    if not runs_jsonl.exists():
        return set()
    out = set()
    for line in runs_jsonl.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if "run_id" in rec and "index" in rec and "reset_failed" not in rec:
            out.add(int(rec["index"]))
    return out


def remaining(runs: list[PlannedRun], done: set[int]) -> list[PlannedRun]:
    return [r for r in runs if r.index not in done]


def complete_blocks(done: set[int], block_size: int) -> int:
    """Number of leading blocks with every run recorded."""
    n = 0
    while all(i in done for i in range(n * block_size, (n + 1) * block_size)):
        n += 1
    return n


@dataclass(frozen=True)
class PauseWindow:
    """A daily local-time window in which no run may be in progress."""

    start: time
    end: time
    tz: str = "Europe/Berlin"

    def windows_around(self, ts: float) -> list[tuple[float, float]]:
        zone = ZoneInfo(self.tz)
        day = datetime.fromtimestamp(ts, tz=zone).date()
        out = []
        for d in (day - timedelta(days=1), day, day + timedelta(days=1)):
            a = datetime.combine(d, self.start, tzinfo=zone)
            b = datetime.combine(d, self.end, tzinfo=zone)
            if b <= a:
                b += timedelta(days=1)
            out.append((a.timestamp(), b.timestamp()))
        return out

    def blocking(self, start_ts: float, end_ts: float) -> tuple[float, float] | None:
        """The window that [start_ts, end_ts] overlaps, if any."""
        for a, b in self.windows_around(start_ts) + self.windows_around(end_ts):
            if start_ts < b and end_ts > a:
                return (a, b)
        return None


# Coach backend backup timer: 03:30 Europe/Berlin plus up to 15 minutes (D-157);
# pause 03:25 to 03:50 (D-175).
COACH_BACKUP_PAUSE = PauseWindow(time(3, 25), time(3, 50))


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
