"""v0.2 capacity check (V02_DESIGN.md "Capacity plan"; D-121 adapted; D-157, D-177).

Three parts, all offline-testable; nothing here changes the server:

  survey    read-only host state before any v0.2 container runs: CPUs, memory,
            pressure, running containers, the Coach backend units and timers, and
            optionally MemAvailable and CPU steal sampled for a while.
  sampling  `HostSampler` writes MemAvailable (/proc/meminfo) every 2 s during a
            run, and `coach_snapshot` reads the Coach units' state, memory and CPU
            (`systemctl show`, read only) before and after each run.
  evaluate  applies the six headroom rules to recorded headroom debug runs and
            picks the load rate, or stops.

Headroom runs are ordinary v0.2 debug runs at one candidate rate:

  .venv/bin/python -m blastradius.v02.run --label debug --seed 901 \\
      --faults G10,G07,G04,C3 --rate 30 --g04-rps 17.1 --root recordings/v02/headroom-30

Rules (all must hold in every run at a candidate):
  1. no container OOM-killed or restarted, except the container the injection
     stops or restarts (redis for G10, the worker for C2);
  2. every container except the one under a CPU injection (the retriever for
     G07) throttled for at most 10% of the fault window (cgroup throttled_usec);
  3. load generator schedule lag p99 over the run at most 50 ms (D-079);
  4. trace completeness at least 0.99;
  5. host MemAvailable at least 1 GiB for the whole run;
  6. every Coach backend unit active before and after the run; their memory and
     CPU before and after are recorded.
Candidates 30, 20, 15 rps in that order; the highest passing one is the load
rate. Stop rule: if 15 rps fails, or rule 5 fails at any candidate, stop and
report to the owner; nothing is shrunk without an owner decision.

  python -m blastradius.v02.capacity survey --out out/v02/capacity/survey.json
  python -m blastradius.v02.capacity evaluate recordings/v02/headroom-30 ...
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import subprocess
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from blastradius.experiment.monitors import RunMonitors
from blastradius.loadgen.runner import percentile, read_records

CANDIDATES = (30.0, 20.0, 15.0)
HEADROOM_FAULTS = ("G10", "G07", "G04", "C3")
THROTTLE_LIMIT = 0.10
LAG_P99_LIMIT_MS = 50.0
COMPLETENESS_LIMIT = 0.99
MEM_AVAILABLE_MIN = 1024**3
PROJECT_PREFIX = "blastradius-"
COACH_PATTERN = "coach-backend*"
SAMPLE_S = 2.0
# Containers an injection stops or restarts on purpose (rule 1).
EXPECTED_RESTARTS = {"G10": "redis", "C2": "worker", "G08": "retriever", "G13": "worker"}
# Container under a CPU injection (rule 2).
CPU_INJECTED = {"G07": "retriever"}

Run = Callable[[list[str]], subprocess.CompletedProcess]


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60)


def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def g04_rps(load_rps: float, measured_llm_rps: float | None = None) -> float:
    """G04 rate limit: 30% of the normal mock_llm request rate (D-110 rule). Before
    it is measured, estimate it as the gateway's allowed share (0.95) plus one
    worker summary call per allowed request: 1.9 x load."""
    base = measured_llm_rps if measured_llm_rps is not None else 1.9 * load_rps
    return round(0.3 * base, 2)


# --- read-only host state -------------------------------------------------


def parse_meminfo(text: str) -> dict[str, int]:
    """/proc/meminfo in bytes."""
    out = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1]) * (1024 if len(parts) > 2 and parts[2] == "kB" else 1)
    return out


def parse_proc_stat_cpu(text: str) -> dict[str, int]:
    first = text.splitlines()[0].split()
    names = ["user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal"]
    return {n: int(v) for n, v in zip(names, first[1:], strict=False)}


def parse_systemctl_show(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def coach_units(run: Run = _run, pattern: str = COACH_PATTERN) -> list[str]:
    res = run(["systemctl", "list-units", pattern, "--all", "--no-legend", "--plain"])
    return sorted({ln.split()[0] for ln in res.stdout.splitlines() if ln.strip()})


def coach_snapshot(run: Run = _run, pattern: str = COACH_PATTERN) -> dict:
    """State, memory and CPU of every Coach backend unit (read only, D-157)."""
    out: dict = {"units": {}, "error": None}
    try:
        for unit in coach_units(run, pattern):
            res = run(["systemctl", "show", unit, "-p",
                       "ActiveState,SubState,MemoryCurrent,MemoryPeak,CPUUsageNSec"])  # fmt: skip
            out["units"][unit] = parse_systemctl_show(res.stdout)
    except (OSError, subprocess.SubprocessError) as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def coach_active(snapshot: dict) -> bool:
    """The Coach backend is up: units were read, at least one is active and none
    has failed. A timer-started one-shot service (the backup) is normally
    inactive between runs, so inactive alone is not a failure (survey,
    2026-12-02)."""
    units = snapshot.get("units") or {}
    if snapshot.get("error") or not units:
        return False
    states = [u.get("ActiveState") for u in units.values()]
    return "active" in states and "failed" not in states


def coach_unchanged(before: dict, after: dict) -> bool:
    """Rule 6: Coach up before and after the run, and every unit that was active
    before is still active after (nothing stopped during the run)."""
    if not (coach_active(before) and coach_active(after)):
        return False
    was = {n for n, u in before["units"].items() if u.get("ActiveState") == "active"}
    now = {n for n, u in after["units"].items() if u.get("ActiveState") == "active"}
    return was <= now


def survey(
    run: Run = _run,
    read: Callable[[str], str] = lambda p: Path(p).read_text(),
    sample_s: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Read-only host survey (V02_DESIGN.md "Read the host state first")."""
    out: dict = {"taken_at": time.time()}
    out["nproc"] = run(["nproc"]).stdout.strip()
    mem = parse_meminfo(read("/proc/meminfo"))
    out["memory_bytes"] = {k: mem.get(k) for k in ("MemTotal", "MemAvailable", "SwapTotal")}
    out["pressure"] = {}
    for kind in ("cpu", "memory", "io"):
        try:
            out["pressure"][kind] = read(f"/proc/pressure/{kind}").strip()
        except OSError as exc:
            out["pressure"][kind] = f"unavailable: {exc}"
    out["docker_stats"] = [
        json.loads(ln)
        for ln in run(
            ["docker", "stats", "--no-stream", "--format", "{{json .}}"]
        ).stdout.splitlines()
        if ln.strip()
    ]
    out["coach"] = coach_snapshot(run)
    timers = run(["systemctl", "list-timers", "--all", "--no-legend", "--plain"]).stdout
    out["coach_timers"] = [ln for ln in timers.splitlines() if "coach" in ln]
    if sample_s > 0:
        samples = []
        prev = parse_proc_stat_cpu(read("/proc/stat"))
        end = time.monotonic() + sample_s
        while time.monotonic() < end:
            sleep(SAMPLE_S)
            cur = parse_proc_stat_cpu(read("/proc/stat"))
            total = sum(cur.values()) - sum(prev.values())
            steal = cur.get("steal", 0) - prev.get("steal", 0)
            avail = parse_meminfo(read("/proc/meminfo")).get("MemAvailable")
            samples.append({"ts": time.time(), "mem_available": avail,
                            "steal_pct": 100.0 * steal / total if total else 0.0})  # fmt: skip
            prev = cur
        out["samples"] = {
            "n": len(samples),
            "mem_available_min": min((s["mem_available"] for s in samples), default=None),
            "steal_pct_mean": (sum(s["steal_pct"] for s in samples) / len(samples))
            if samples
            else None,
            "steal_pct_max": max((s["steal_pct"] for s in samples), default=None),
        }
    return out


# --- sampling during runs -------------------------------------------------


class HostSampler:
    """MemAvailable every 2 s into meminfo.csv (raw folder, not a recording file)."""

    def __init__(self, out: Path, read: Callable[[], str] | None = None) -> None:
        self.out = out
        self.read = read or (lambda: Path("/proc/meminfo").read_text())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sample(self, f) -> None:
        mem = parse_meminfo(self.read())
        f.write(f"{time.time():.3f},{mem.get('MemAvailable', '')}\n")
        f.flush()

    def _loop(self) -> None:
        with (self.out / "meminfo.csv").open("w") as f:
            f.write("ts,mem_available_bytes\n")
            while not self._stop.is_set():
                self.sample(f)
                self._stop.wait(SAMPLE_S)

    def start(self) -> HostSampler:
        self.out.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


class V02Monitors(RunMonitors):
    """The v0.1 run monitors plus the MemAvailable sampler (rule 5)."""

    def __init__(self, out: Path, *args, **kwargs) -> None:
        super().__init__(out, *args, **kwargs)
        self._host = HostSampler(out)

    def start(self) -> V02Monitors:
        super().start()
        self._host.start()
        return self

    def stop(self) -> None:
        self._host.stop()
        super().stop()


# --- evaluation -----------------------------------------------------------


def read_cgroup_csv(path: Path) -> dict[str, list[dict]]:
    """raw cgroup.csv; empty cells (memory fields of v0.2) are None."""
    out: dict[str, list[dict]] = defaultdict(list)
    with path.open() as f:
        for row in csv.DictReader(f):
            out[row["container"]].append(
                {
                    k: (float(v) if k == "ts" else (int(v) if v not in ("", None) else None))
                    for k, v in row.items()
                    if k != "container"
                }
            )
    return out


def _sample(rows: list[dict], t: float, key: str, after: bool) -> tuple[float, int] | None:
    """Last sample at or before t (after=False) or first at or after t (after=True),
    falling back to the nearest one on the other side."""
    rows = [r for r in rows if r.get(key) is not None]
    if not rows:
        return None
    before = [r for r in rows if r["ts"] <= t]
    later = [r for r in rows if r["ts"] >= t]
    first_after = later[0] if later else before[-1]
    last_before = before[-1] if before else later[0]
    r = first_after if after else last_before
    return r["ts"], r[key]


def throttle_share(rows: list[dict], start: float, end: float) -> float | None:
    """Throttled time over a span that covers the fault window, from the samples
    around it (cgroup.csv is sampled every 2 s)."""
    a = _sample(rows, start, "throttled_usec", after=False)
    b = _sample(rows, end, "throttled_usec", after=True)
    if a is None or b is None or b[0] <= a[0]:
        return None
    return max(0, b[1] - a[1]) / 1e6 / (b[0] - a[0])


def oom_increases(cg: dict[str, list[dict]]) -> dict[str, int]:
    out = {}
    for name, rows in cg.items():
        kills = [r["oom_kill"] for r in rows if r.get("oom_kill") is not None]
        inc = sum(max(0, b - a) for a, b in itertools.pairwise(kills))
        if inc:
            out[name] = inc
    return out


def mem_available_min(path: Path) -> int | None:
    if not path.exists():
        return None
    vals = [
        int(r["mem_available_bytes"])
        for r in csv.DictReader(path.open())
        if r["mem_available_bytes"] not in ("", None)
    ]
    return min(vals) if vals else None


def _container(service: str) -> str:
    return f"{PROJECT_PREFIX}{service}-1"


def evaluate_run(run_dir: Path, raw_dir: Path) -> dict:
    gt = json.loads((run_dir / "ground_truth.json").read_text())
    manifest = json.loads((run_dir / "manifest.json").read_text())
    sid = gt.get("params", {}).get("schedule_id") or _schedule_id(gt)
    cg = read_cgroup_csv(raw_dir / "cgroup.csv")
    start, end = _ts(gt["inject_issued_at"]), _ts(gt["revert_issued_at"])

    allowed = EXPECTED_RESTARTS.get(sid)
    changes = [
        c for c in manifest["checks"].get("container_changes", [])
        if not (allowed and c.startswith(_container(allowed) + ":"))
    ]  # fmt: skip
    ooms = oom_increases(cg)

    skip = CPU_INJECTED.get(sid)
    throttle = {
        name: throttle_share(rows, start, end)
        for name, rows in sorted(cg.items())
        if not (skip and name == _container(skip))
    }
    over = {n: s for n, s in throttle.items() if s is not None and s > THROTTLE_LIMIT}

    records = read_records(run_dir / "requests.csv.gz")
    lags = [(r.sent_ts - r.planned_ts) * 1000 for r in records if r.sent_ts is not None]
    lag_p99 = percentile(lags, 99)
    ratio = manifest["trace_completeness"]["ratio"]
    mem_min = mem_available_min(raw_dir / "meminfo.csv")
    coach_before = manifest.get("reset", {}).get("coach")
    coach_after = manifest["checks"].get("post_run", {}).get("coach")

    rules = {
        "1_no_oom_or_restart": not changes and not ooms,
        "2_throttle_le_10pct": bool(throttle) and not over,
        "3_lag_p99_le_50ms": lag_p99 is not None and lag_p99 <= LAG_P99_LIMIT_MS,
        "4_trace_completeness_ge_0.99": ratio >= COMPLETENESS_LIMIT,
        "5_mem_available_ge_1gib": mem_min is not None and mem_min >= MEM_AVAILABLE_MIN,
        "6_coach_active": bool(coach_before)
        and bool(coach_after)
        and coach_unchanged(coach_before, coach_after),
    }
    return {
        "run_id": gt["run_id"],
        "condition": sid,
        "load_rps": manifest["load_rps"],
        "injection_verified": gt["injection_verified"],
        "container_changes": changes,
        "oom_kill_increases": ooms,
        "throttle_share": throttle,
        "throttle_over_limit": over,
        "lag_p99_ms": lag_p99,
        "trace_completeness": ratio,
        "mem_available_min_bytes": mem_min,
        "coach_before": coach_before,
        "coach_after": coach_after,
        "rules": rules,
        "passed": all(rules.values()) and gt["injection_verified"],
    }


def _schedule_id(gt: dict) -> str | None:
    """Condition id from the ground truth (fault name for faults, decoy for controls)."""
    from blastradius.v02.faults import catalog

    for sid, fault in catalog(g04_rps=1.0).items():
        if fault.fault_name == gt["fault_name"]:
            return sid
    return None


def decide(results: list[dict]) -> dict:
    """Per candidate rate: passed if every headroom condition ran at that rate and
    every run passed. Picks the highest passing candidate, or stops (stop rule)."""
    by_rate: dict[float, list[dict]] = defaultdict(list)
    for r in results:
        by_rate[float(r["load_rps"])].append(r)
    candidates = {}
    for rate in CANDIDATES:
        runs = by_rate.get(rate, [])
        conds = {r["condition"] for r in runs}
        missing = sorted(set(HEADROOM_FAULTS) - conds)
        candidates[rate] = {
            "ran": bool(runs),
            "missing_conditions": missing,
            "passed": bool(runs) and not missing and all(r["passed"] for r in runs),
            "rule5_failed": any(not r["rules"]["5_mem_available_ge_1gib"] for r in runs),
            "failed_rules": sorted(
                {k for r in runs for k, ok in r["rules"].items() if not ok}
                | (
                    {"injection_not_verified"}
                    if any(not r["injection_verified"] for r in runs)
                    else set()
                )
            ),
        }
    out: dict = {"candidates": {str(k): v for k, v in candidates.items()}}
    if any(c["rule5_failed"] for c in candidates.values()):
        out.update(decision="stop", reason="host MemAvailable under 1 GiB (rule 5)")
        return out
    for rate in CANDIDATES:  # in order: 30, then 20, then 15
        c = candidates[rate]
        if not c["ran"]:
            out.update(decision="run_next", next_rate=rate)
            return out
        if c["passed"]:
            out.update(decision="load_rate", load_rps=rate, g04_rps_estimate=g04_rps(rate))
            return out
    out.update(decision="stop", reason="15 rps failed")
    return out


def evaluate_roots(roots: list[Path]) -> dict:
    results = []
    for root in roots:
        for line in (root / "runs.jsonl").read_text().splitlines():
            rec = json.loads(line)
            if "run_id" not in rec or "reset_failed" in rec:
                continue
            run_dir = root / rec["run_id"]
            raw = root / ".raw" / rec["run_id"]
            results.append(evaluate_run(run_dir, raw))
    return {"runs": results, **decide(results)}


def main() -> None:
    p = argparse.ArgumentParser(prog="blastradius.v02.capacity")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("survey", help="read-only host state")
    s.add_argument("--out", type=Path, required=True)
    s.add_argument("--sample-s", type=float, default=0.0, help="sample MemAvailable and steal")
    e = sub.add_parser("evaluate", help="apply the headroom rules to recorded runs")
    e.add_argument("roots", type=Path, nargs="+")
    e.add_argument("--out", type=Path, default=None)
    args = p.parse_args()
    report = survey(sample_s=args.sample_s) if args.cmd == "survey" else evaluate_roots(args.roots)
    text = json.dumps(report, indent=1, default=str)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
