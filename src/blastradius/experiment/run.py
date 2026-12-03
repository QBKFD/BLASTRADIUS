"""Experiment runner: one run per PlannedRun (PLAN.md experiment protocol).

Timeline of one run:
  reset -> host monitors and load start -> settle 30 s + baseline 120 s + seeded
  0..30 s -> inject, confirm, hold 120 s, revert, confirm (injector.execute) ->
  at least 60 s recovery after the revert is confirmed -> load generator finishes
  -> wait 10 s for span export -> export and write the run directory.

The recording window is [first planned request, load generator finished]. The
load generator runs long enough for a revert of up to 30 s; a slower revert
shortens the recovery and the manifest says so (`run.recovery_truncated`).

Everything that touches docker, HTTP or the clock is passed in, so the runner is
unit-tested with fakes. Usage on the server, from the repo root:

  .venv/bin/python -m blastradius.experiment.run --label debug --seed 7 \
      --faults F1,F2,F3,F4,F5,F6,control --rate 40 --f3-rps 11.4 \
      --root recordings/debug --deadline 2026-11-29T09:45:00Z
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import fcntl
import json
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from blastradius.experiment import recorder
from blastradius.experiment.reset import ResetError, ToxiproxyApi, reset
from blastradius.experiment.schedule import (
    EXPORT_WAIT_S,
    FAULT_S,
    RECOVERY_S,
    SETTLE_S,
    VERIFY_TIMEOUT_S,
    PlannedRun,
    build_schedule,
    fixed_order,
    new_run_id,
)
from blastradius.injector.execute import RevertError, execute
from blastradius.injector.faults import Fault, catalog
from blastradius.injector.ground_truth import GroundTruth, utc_iso
from blastradius.injector.interfaces import InjectorContext
from blastradius.loadgen.runner import CLIENT_TIMEOUT_S, OVERFLOW, read_records

LOCK_PATH = Path.home() / "blastradius.lock"
SCRAPE_INTERVAL_S = 5.0
LLM_LATENCY_SEED = 0  # MOCK_LLM_LATENCY_SEED in compose.yaml
# Reset, export and checks around the load generator run, for deadline checks.
OVERHEAD_S = 180.0


def parse_utc(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class LoadHandle(Protocol):
    async def wait(self) -> dict: ...


class Loadgen(Protocol):
    async def start(self, run: PlannedRun, rate: float) -> LoadHandle: ...

    def log_path(self, run: PlannedRun) -> Path: ...


class Monitors(Protocol):
    def start(self) -> Monitors: ...

    def stop(self) -> None: ...


class Exporter(Protocol):
    async def export(self, run_dir: Path, start: float, end: float) -> dict: ...

    async def describe_images(self) -> dict: ...

    async def container_states(self) -> list: ...


@dataclass
class RunDeps:
    ctx: InjectorContext
    toxiproxy: ToxiproxyApi
    loadgen: Loadgen
    monitors: Callable[[Path], Monitors]
    exporter: Exporter
    git_sha: str
    rate: float
    f3_rps: float
    repo: Path = Path(".")
    now: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    monotonic: Callable[[], float] = time.monotonic
    restart_jaeger: Callable[[], Awaitable[None]] | None = None
    probe_proxies: Callable[[], Awaitable[dict[str, bool]]] | None = None
    # v0.2 hooks (D-176); None keeps the v0.1 behaviour.
    fault_for: Callable[[PlannedRun], Fault] | None = None
    reset_fn: Callable[[], Awaitable[dict]] | None = None
    # Post-run check; a result with "clean": False fails the run and stops the
    # batch (v0.2: no netem qdisc left, D-175).
    post_run: Callable[[], Awaitable[dict]] | None = None
    config_files: tuple[str, ...] = recorder.CONFIG_FILES


@dataclass
class RunResult:
    run_id: str
    run_dir: Path
    ground_truth: GroundTruth
    checks: dict = field(default_factory=dict)
    ok: bool = True


class InjectorLog:
    def __init__(self, path: Path, now: Callable[[], float]) -> None:
        self.path = path
        self.now = now

    def write(self, message: str) -> None:
        with self.path.open("a") as f:
            f.write(f"{utc_iso(self.now())} {message}\n")


class _StopOnce:
    def __init__(self, monitors: Monitors) -> None:
        self.monitors = monitors
        self.stopped = False

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            self.monitors.stop()


def raw_dir(run_dir: Path) -> Path:
    """Monitor output, kept next to the run directory, not inside it, so the run
    directory holds exactly the files of RECORDING_FORMAT.md."""
    return run_dir.parent / ".raw" / run_dir.name


async def run_one(run: PlannedRun, root: Path, deps: RunDeps) -> RunResult:
    run_dir = root / run.run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    log = InjectorLog(run_dir / "injector.log", deps.now)
    if deps.fault_for is not None:
        fault = deps.fault_for(run)
    else:
        fault = catalog(f3_rps=deps.f3_rps, duration_s=int(FAULT_S))[
            "none" if run.fault_id == "control" else run.fault_id
        ]

    log.write(f"reset start run {run.run_id} label {run.label}")
    if deps.reset_fn is not None:
        reset_info = await deps.reset_fn()
    else:
        reset_info = await reset(
            deps.ctx,
            deps.toxiproxy,
            deps.sleep,
            deps.monotonic,
            restart_jaeger=deps.restart_jaeger,
            probe_proxies=deps.probe_proxies,
        )
    log.write(f"reset done {json.dumps(reset_info)}")
    states_before = await deps.exporter.container_states()

    monitors = _StopOnce(deps.monitors(raw_dir(run_dir)).start())
    try:
        return await _run_loaded(run, run_dir, deps, log, fault, reset_info, states_before,
                                 monitors)  # fmt: skip
    except BaseException as exc:
        monitors.stop()
        log.write(f"run aborted: {type(exc).__name__}: {exc}")
        raise


async def _run_loaded(run, run_dir, deps, log, fault, reset_info, states_before, monitors):
    load_start = deps.now()
    spike = getattr(fault, "load_spike", None)
    if spike:
        # v0.2 decoy C3: the spike starts at the placebo incident time.
        spike = {"start_s": round(run.pre_incident_s, 3), **spike}
        handle = await deps.loadgen.start(run, deps.rate, spike=spike)
    else:
        handle = await deps.loadgen.start(run, deps.rate)
    load_end_planned = load_start + run.loadgen_duration_s
    log.write(
        f"load start rate {deps.rate} seed {run.load_seed} duration {run.loadgen_duration_s:.3f}"
        + (f" spike {json.dumps(spike)}" if spike else "")
    )

    await deps.sleep(run.pre_incident_s)
    log.write(f"inject {fault.fault_id} {fault.fault_name} params {json.dumps(fault.params)}")
    try:
        gt = await execute(
            fault,
            deps.ctx,
            run.run_id,
            FAULT_S,
            deps.git_sha,
            now=deps.now,
            sleep=deps.sleep,
            monotonic=deps.monotonic,
            verify_timeout_s=VERIFY_TIMEOUT_S,
        )
    except RevertError as exc:
        exc.record.write(run_dir)
        log.write(f"revert not confirmed: {exc}; runner stops")
        raise
    log.write(
        f"inject confirmed {gt.inject_confirmed_at} verified {gt.injection_verified}; "
        f"revert issued {gt.revert_issued_at} confirmed {gt.revert_confirmed_at}"
    )

    recovery_end = parse_utc(gt.revert_confirmed_at) + RECOVERY_S
    await deps.sleep(max(0.0, recovery_end - deps.now()))
    load_summary = await handle.wait()
    load_done = deps.now()
    monitors.stop()
    log.write("load done")
    await deps.sleep(EXPORT_WAIT_S)

    shutil.copyfile(deps.loadgen.log_path(run), run_dir / "requests.csv.gz")
    records = read_records(run_dir / "requests.csv.gz")
    run_start = min((r.planned_ts for r in records), default=load_start)
    export_end = max(load_done, recovery_end)
    exported = await deps.exporter.export(run_dir, run_start, export_end)

    raw = raw_dir(run_dir)
    (run_dir / "host_vmstat.csv").write_text(
        recorder.vmstat_csv((raw / "vmstat.txt").read_text().splitlines())
    )
    shutil.copyfile(raw / "docker_stats.csv", run_dir / "docker_stats.csv")
    # D-120: the incident time is when the injector issues the command; the
    # confirmation time stays in ground_truth.json.
    incident = gt.inject_issued_at
    (run_dir / "incident.json").write_text(json.dumps({"incident_time": incident}) + "\n")
    gt.write(run_dir)

    sent = sum(r.status != OVERFLOW for r in records)
    completeness = recorder.trace_completeness(
        len(recorder.gateway_server_trace_ids(run_dir / "traces.jsonl.gz")), sent
    )
    states_after = await deps.exporter.container_states()
    checks = _checks(run_dir, (run_start, export_end), states_before, states_after)
    checks["recovery_truncated"] = recovery_end > load_end_planned
    if deps.post_run is not None:
        checks["post_run"] = await deps.post_run()
        log.write(f"post-run check {json.dumps(checks['post_run'], default=str)}")
    flags = [recorder.COMPLETENESS_FLAG] if completeness["below_threshold"] else []

    manifest = {
        "run_id": run.run_id,
        "label": run.label,
        "git_sha": deps.git_sha,
        "image_digests": await deps.exporter.describe_images(),
        "config_hashes": recorder.config_hashes(deps.repo, deps.config_files),
        "seeds": {"load": run.load_seed, "llm_latency": LLM_LATENCY_SEED},
        "load_rps": deps.rate,
        "scrape_interval_s": SCRAPE_INTERVAL_S,
        "loadgen_timeout_s": CLIENT_TIMEOUT_S,
        "phases": {
            "run_start": round(run_start, 3),
            "settle_end": round(run_start + SETTLE_S, 3),
            "export_end": round(export_end, 3),
        },
        "trace_completeness": completeness,
        "flags": flags,
        "run": {
            "index": run.index,
            "load_start_host": round(load_start, 3),
            "load_end_planned": round(load_end_planned, 3),
            "load_done": round(load_done, 3),
            "recovery_end": round(recovery_end, 3),
        },
        "reset": reset_info,
        "loadgen": load_summary,
        "export": exported,
        "checks": checks,
    }
    recorder.check_manifest_has_no_fault(manifest, asdict(gt))
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str) + "\n")
    log.write(f"run done checks {json.dumps(checks, default=str)}")
    ok = (
        gt.injection_verified
        and checks["post_run_healthy"]
        and not checks["recovery_truncated"]
        and checks.get("post_run", {}).get("clean", True)
        and not flags
    )
    return RunResult(run.run_id, run_dir, gt, checks, ok)


def _checks(run_dir: Path, window: tuple[float, float], before: list, after: list) -> dict:
    from blastradius.scripts import hostmon

    vm_rows = max(0, len((run_dir / "host_vmstat.csv").read_text().splitlines()) - 1)
    duration = window[1] - window[0]
    up = recorder.up_samples(run_dir / "metrics.json.gz")
    healthy = len(after) == len(before) and all(
        s.status == "running" and s.health in ("healthy", "none") for s in after
    )
    return {
        **memory_peaks(run_dir / "docker_stats.csv"),
        "window_s": round(duration, 3),
        "vmstat_rows": vm_rows,
        "vmstat_rows_ok": vm_rows >= duration - 5,
        "up_samples": {job: len(v) for job, v in up.items()},
        "up_zero_samples": {job: sum(1 for _, x in v if x != 1.0) for job, v in up.items()},
        "container_changes": hostmon.state_problems(before, after),
        "post_run_healthy": healthy,
    }


def memory_peaks(docker_stats: Path) -> dict:
    """Actual memory peak per container and of the per-sample total over the run,
    from docker_stats.csv (D-159: limits total at most 4 GB, peak reported per run)."""
    import csv

    per: dict[str, int] = {}
    totals: dict[str, int] = {}
    with docker_stats.open() as f:
        for row in csv.DictReader(f):
            if not row.get("mem_bytes"):
                continue
            mem = int(row["mem_bytes"])
            name = row["container"]
            per[name] = max(per.get(name, 0), mem)
            totals[row["ts"]] = totals.get(row["ts"], 0) + mem
    mib = 2**20
    return {
        "memory_peak_mib": {k: round(v / mib, 1) for k, v in sorted(per.items())},
        "memory_total_peak_mib": round(max(totals.values()) / mib, 1) if totals else None,
    }


@contextmanager
def server_lock(path: Path = LOCK_PATH, timeout_s: float = 1800.0, poll_s: float = 5.0):
    """flock on ~/blastradius.lock, shared with the scheduled baseline sessions."""
    path.touch(exist_ok=True)
    fd = os.open(path, os.O_RDWR)
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"lock {path} held by another job") from None
                time.sleep(poll_s)
        yield
    finally:
        os.close(fd)


def fits_before(run: PlannedRun, now: float, deadline: float | None) -> bool:
    """True if the run, with reset and export, ends before `deadline`."""
    if deadline is None:
        return True
    return now + run.loadgen_duration_s + EXPORT_WAIT_S + OVERHEAD_S <= deadline


def result_line(result: RunResult, index: int | None = None) -> str:
    gt = asdict(result.ground_truth)
    return json.dumps(
        {
            "run_id": result.run_id,
            "index": index,
            "ok": result.ok,
            "fault_id": gt["fault_id"],
            "verified": gt["injection_verified"],
            "incident_time": gt["inject_issued_at"],
            "inject_confirmed_at": gt["inject_confirmed_at"],
            "checks": result.checks,
        },
        default=str,
    )


RESET_ATTEMPTS = 3  # D-164


async def wait_for_pauses(run: PlannedRun, pauses, now, sleep) -> None:
    """No run may be in progress inside a pause window (v0.2, D-175): if the run
    would overlap one, wait until it ends."""
    while True:
        t = now()
        end = t + run.loadgen_duration_s + EXPORT_WAIT_S + OVERHEAD_S
        blocking = next((w for p in pauses if (w := p.blocking(t, end))), None)
        if blocking is None:
            return
        print(json.dumps({"paused_until": blocking[1], "next_index": run.index}), flush=True)
        await sleep(max(1.0, blocking[1] - t))


async def run_batch(
    runs: list[PlannedRun],
    root: Path,
    make_deps,
    deadline: float | None,
    lock_path: Path = LOCK_PATH,
    pauses: tuple = (),
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
):
    """Runs in order, each under the server lock. Stops before a run that would
    not finish by `deadline`, after a revert that was not confirmed, and after a
    run whose post-run check is not clean. Waits out pause windows. A run whose
    reset fails (before any load) is run again with the same seed and a new run
    id, up to RESET_ATTEMPTS times (D-164)."""
    root.mkdir(parents=True, exist_ok=True)
    results = []
    for planned in runs:
        run = planned
        for attempt in range(1, RESET_ATTEMPTS + 1):
            await wait_for_pauses(run, pauses, now, sleep)
            if not fits_before(run, now(), deadline):
                print(json.dumps({"stopped": "deadline", "next": run.fault_id}))
                return results
            try:
                with server_lock(lock_path):
                    async with make_deps() as deps:
                        result = await run_one(run, root, deps)
                break
            except ResetError as exc:
                failed = root / ".reset-failed"
                failed.mkdir(exist_ok=True)
                if (root / run.run_id).exists():
                    shutil.move(str(root / run.run_id), str(failed / run.run_id))
                note = {"reset_failed": run.run_id, "attempt": attempt, "error": str(exc)}
                with (root / "runs.jsonl").open("a") as f:
                    f.write(json.dumps(note) + "\n")
                print(json.dumps(note), flush=True)
                if attempt == RESET_ATTEMPTS:
                    raise
                run = dataclasses.replace(run, run_id=new_run_id())
        line = result_line(result, planned.index)
        with (root / "runs.jsonl").open("a") as f:
            f.write(line + "\n")
        print(line, flush=True)
        results.append(result)
        if result.checks.get("post_run", {}).get("clean", True) is False:
            print(json.dumps({"stopped": "post_run_check", "run_id": result.run_id}), flush=True)
            return results
    return results


DEV_SEEDS = range(10_000, 20_000)  # D-165
TEST_SEEDS = range(20_000, 30_000)


FREEZE_TAG = "v0.1-freeze"  # D-042, D-170


def check_label_seed(label: str, seed: int, frozen: bool = False) -> None:
    """D-165: dev runs only with dev seeds. Test runs only with test seeds and
    only from a checkout at or after the freeze tag (D-042)."""
    if label == "test":
        if not frozen:
            raise SystemExit(f"test runs need HEAD at or after tag {FREEZE_TAG} (D-042)")
        if seed not in TEST_SEEDS:
            raise SystemExit(f"test runs need a test seed (20000 to 29999), got {seed}")
    if label == "dev" and seed not in DEV_SEEDS:
        raise SystemExit(f"dev runs need a dev seed (10000 to 19999), got {seed}")
    if label == "debug" and (seed in DEV_SEEDS or seed in TEST_SEEDS):
        raise SystemExit(f"debug runs must not use dev or test seeds, got {seed}")


def parse_counts(text: str) -> dict[str, int]:
    out = {}
    for item in text.split(","):
        name, _, n = item.partition("=")
        out[name.strip()] = int(n)
    return out


def write_schedule(runs: list[PlannedRun], root: Path, seed: int) -> Path:
    """The seeded order, written before the first run; outside every run directory."""
    path = root / ".schedule" / f"seed-{seed}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([dataclasses.asdict(r) for r in runs], indent=1) + "\n")
    return path


def main() -> None:
    import contextlib

    import httpx

    from blastradius.experiment import server
    from blastradius.experiment.monitors import RunMonitors

    parser = argparse.ArgumentParser(prog="blastradius.experiment.run")
    parser.add_argument("--label", required=True, choices=["debug", "dev", "test"])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--faults", help="fixed order, comma list, e.g. F1,F2,control")
    group.add_argument("--counts", help="seeded order (D-030), e.g. F1=5,F2=5,control=5")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--rate", type=float, required=True)
    parser.add_argument("--f3-rps", type=float, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--deadline", default=None, help="ISO UTC; no run starts that ends later")
    args = parser.parse_args()
    repo = Path.cwd()
    check_label_seed(args.label, args.seed, frozen=server.is_frozen(repo, FREEZE_TAG))

    sha = server.git_sha(repo)

    @contextlib.asynccontextmanager
    async def make_deps():
        async with httpx.AsyncClient(timeout=10.0) as http:
            yield RunDeps(
                ctx=server.injector_context(repo, http),
                toxiproxy=ToxiproxyApi(http),
                loadgen=server.ComposeLoadgen(repo),
                monitors=RunMonitors,
                exporter=server.ServerExporter(repo),
                git_sha=sha,
                rate=args.rate,
                f3_rps=args.f3_rps,
                repo=repo,
                restart_jaeger=server.jaeger_restarter(http),
                probe_proxies=server.proxy_prober(ToxiproxyApi(http)),
            )

    if args.counts:
        runs = build_schedule(args.seed, parse_counts(args.counts), args.label)
        write_schedule(runs, args.root, args.seed)
    else:
        runs = fixed_order(args.seed, args.faults.split(","), args.label)
    deadline = parse_utc(args.deadline) if args.deadline else None
    asyncio.run(run_batch(runs, args.root, make_deps, deadline))


if __name__ == "__main__":
    main()
