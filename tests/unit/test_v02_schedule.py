"""v0.2 block schedule, resume, Coach backup pause and load spike (D-175, D-176)."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from blastradius.experiment import run as runner
from blastradius.injector.ground_truth import GroundTruth
from blastradius.loadgen import prompts as prompt_set
from blastradius.loadgen.schedule import Spike, build_schedule
from blastradius.v02 import faults as F
from blastradius.v02 import run as v02run
from blastradius.v02 import schedule as S

ROOT = Path(__file__).resolve().parents[2]


def ts(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def test_each_block_holds_every_condition_once() -> None:
    runs = S.build_block_schedule(30001, F.SCHEDULE_IDS, 3, "dev")
    assert len(runs) == 39 and [r.index for r in runs] == list(range(39))
    for b in range(3):
        block = [r.fault_id for r in runs[b * 13 : (b + 1) * 13]]
        assert sorted(block) == sorted(F.SCHEDULE_IDS)
    again = S.build_block_schedule(30001, F.SCHEDULE_IDS, 3, "dev")
    assert [(r.fault_id, r.load_seed, r.baseline_extra_s) for r in runs] == [
        (r.fault_id, r.load_seed, r.baseline_extra_s) for r in again
    ]
    assert {r.run_id for r in runs}.isdisjoint({r.run_id for r in again})
    other = S.build_block_schedule(30002, F.SCHEDULE_IDS, 3, "dev")
    assert [r.fault_id for r in other] != [r.fault_id for r in runs]
    with pytest.raises(ValueError):
        S.build_block_schedule(1, ["G01", "G01"], 1, "dev")


def test_schedule_written_once_and_resumed(tmp_path: Path) -> None:
    root = tmp_path / "rec"
    runs = v02run.plan_runs("dev", 30001, root, blocks=2)
    assert len(runs) == 26
    with pytest.raises(FileExistsError):
        v02run.plan_runs("dev", 30001, root, blocks=2)
    lines = [
        {"run_id": runs[0].run_id, "index": 0, "ok": True},
        {"reset_failed": runs[1].run_id, "attempt": 1, "error": "x"},
        {"run_id": "r_other", "index": 1, "ok": False},
        {"run_id": runs[2].run_id, "index": 2, "ok": True},
    ]
    (root / "runs.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    left = v02run.plan_runs("dev", 30001, root, blocks=2, resume=True)
    assert [r.index for r in left] == list(range(3, 26))
    assert left[0].run_id == runs[3].run_id  # stored run ids, not new ones
    with pytest.raises(ValueError):
        v02run.plan_runs("dev", 30001, root, blocks=3, resume=True)
    assert S.complete_blocks(set(range(13)) | {20}, 13) == 1
    assert S.complete_blocks({0, 1}, 13) == 0


def test_test_and_dev_counts_match_d179() -> None:
    from collections import Counter

    test = S.build_block_schedule(35001, F.SCHEDULE_IDS, *S.PLANS["test"][:1], "test",
                                  extras=S.PLANS["test"][1])  # fmt: skip
    dev = S.build_block_schedule(30001, F.SCHEDULE_IDS, S.PLANS["dev"][0], "dev",
                                 extras=S.PLANS["dev"][1])  # fmt: skip
    assert len(test) == 110 and len(dev) == 29
    t, d = Counter(r.fault_id for r in test), Counter(r.fault_id for r in dev)
    assert all(t[g] == 8 for g in F.SCHEDULE_IDS if g.startswith("G"))
    assert all(t[c] == 10 for c in ("C1", "C2", "C3"))
    assert all(d[g] == 2 for g in F.SCHEDULE_IDS if g.startswith("G"))
    assert all(d[c] == 3 for c in ("C1", "C2", "C3"))
    # extras dealt over the blocks: the first 6 test blocks have 14 runs, the last 2 have 13
    sizes, i = [], 0
    for b in range(8):
        n = 13 + (1 if b < 6 else 0)
        block = test[i : i + n]
        assert set(r.fault_id for r in block) == set(F.SCHEDULE_IDS)
        sizes.append(n)
        i += n
    assert i == 110


def test_fixed_order_for_debug_and_unknown_ids(tmp_path: Path) -> None:
    runs = v02run.plan_runs("debug", 900, tmp_path, faults=["G11", "C3", "G07"])
    assert [r.fault_id for r in runs] == ["G11", "C3", "G07"]  # G07: headroom only
    with pytest.raises(SystemExit):
        v02run.plan_runs("debug", 900, tmp_path, faults=["F1"])


def test_label_seed_guard() -> None:
    v02run.check_label_seed("dev", 30001)
    v02run.check_label_seed("test", 35001, frozen=True)
    v02run.check_label_seed("debug", 900)
    for label, seed, frozen in (
        ("dev", 10001, False), ("test", 35001, False), ("test", 30001, True),
        ("debug", 30001, False), ("debug", 20001, False),
    ):  # fmt: skip
        with pytest.raises(SystemExit):
            v02run.check_label_seed(label, seed, frozen)


def test_coach_backup_pause_window() -> None:
    w = S.COACH_BACKUP_PAUSE
    # Winter (CET = UTC+1): the window is 02:25 to 02:50 UTC.
    assert w.blocking(ts("2026-12-08T02:00:00Z"), ts("2026-12-08T02:20:00Z")) is None
    blocked = w.blocking(ts("2026-12-08T02:10:00Z"), ts("2026-12-08T02:30:00Z"))
    assert blocked == (ts("2026-12-08T02:25:00Z"), ts("2026-12-08T02:50:00Z"))
    assert w.blocking(ts("2026-12-08T02:50:00Z"), ts("2026-12-08T03:00:00Z")) is None
    # Summer (CEST = UTC+2): 01:25 to 01:50 UTC.
    assert w.blocking(ts("2027-07-01T01:40:00Z"), ts("2027-07-01T01:45:00Z")) is not None
    # A run across midnight UTC still sees the right day.
    assert w.blocking(ts("2026-12-07T23:55:00Z"), ts("2026-12-08T00:05:00Z")) is None


class FakeClock:
    def __init__(self, t: float) -> None:
        self.t = t
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def fake_batch(monkeypatch, clock: FakeClock, clean: list[bool]):
    started: list[tuple[str, float]] = []

    async def fake_run_one(run, root, deps):
        started.append((run.run_id, clock.t))
        clock.t += run.loadgen_duration_s + 60
        gt = GroundTruth(run.run_id, "none", "control_plain", "none", "none", "none")
        checks = {"post_run": {"clean": clean.pop(0)}} if clean else {}
        ok = checks.get("post_run", {}).get("clean", True)
        return runner.RunResult(run.run_id, root / run.run_id, gt, checks, ok)

    @contextlib.asynccontextmanager
    async def make_deps():
        yield None

    monkeypatch.setattr(runner, "run_one", fake_run_one)
    return started, make_deps


async def test_run_batch_waits_out_the_pause(tmp_path: Path, monkeypatch) -> None:
    clock = FakeClock(ts("2026-12-08T02:20:00Z"))
    started, make_deps = fake_batch(monkeypatch, clock, [])
    runs = v02run.plan_runs("debug", 900, tmp_path, faults=["C1"])
    await runner.run_batch(
        runs, tmp_path / "rec", make_deps, None, tmp_path / "lock",
        pauses=(S.COACH_BACKUP_PAUSE,), now=clock.now, sleep=clock.sleep,
    )  # fmt: skip
    assert started[0][1] == ts("2026-12-08T02:50:00Z")
    line = json.loads((tmp_path / "rec" / "runs.jsonl").read_text().splitlines()[0])
    assert line["index"] == 0


async def test_run_batch_stops_after_unclean_post_run_check(tmp_path: Path, monkeypatch) -> None:
    clock = FakeClock(ts("2026-12-08T12:00:00Z"))
    started, make_deps = fake_batch(monkeypatch, clock, [True, False, True])
    runs = v02run.plan_runs("debug", 900, tmp_path, faults=["C1", "G11", "C2"])
    results = await runner.run_batch(
        runs, tmp_path / "rec", make_deps, None, tmp_path / "lock", now=clock.now, sleep=clock.sleep
    )
    assert len(started) == 2 and [r.ok for r in results] == [True, False]


def test_load_spike_adds_arrivals_only_in_its_window() -> None:
    prompts = prompt_set.load(ROOT / "data" / "prompts.jsonl")
    base = build_schedule(7, 20.0, 400.0, prompts)
    assert build_schedule(7, 20.0, 400.0, prompts, spike=None) == base
    spiked = build_schedule(7, 20.0, 400.0, prompts, spike=Spike(200.0, 60.0, 1.5))
    outside = [r.offset_s for r in spiked if not 200.0 <= r.offset_s < 260.0]
    assert outside == [r.offset_s for r in base if not 200.0 <= r.offset_s < 260.0]
    n_base = sum(200.0 <= r.offset_s < 260.0 for r in base)
    n_spike = sum(200.0 <= r.offset_s < 260.0 for r in spiked)
    assert 1.3 < n_spike / n_base < 1.7
    assert [r.index for r in spiked] == list(range(len(spiked)))
    assert len({r.request_id for r in spiked}) == len(spiked)
    with pytest.raises(ValueError):
        build_schedule(7, 20.0, 400.0, prompts, spike=Spike(10.0, 60.0, 0.5))


def test_utc_helper() -> None:
    assert S.utc(0.0) == datetime.fromtimestamp(0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
