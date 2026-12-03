"""v0.2 capacity check: survey parsing, Coach snapshots, the six headroom rules and
the rate decision (V02_DESIGN.md "Capacity plan"). No server, no docker."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from blastradius.loadgen.runner import RequestRecord, write_records
from blastradius.v02 import capacity as cap

GIB = 1024**3
T0 = 1_800_000_000.0
MEMINFO = "MemTotal:        8000000 kB\nMemAvailable:    3000000 kB\nSwapTotal: 0 kB\n"
STAT = "cpu  100 0 50 1000 5 0 0 2 0 0\ncpu0 1 2 3\n"
COACH_TIMER = "Thu 2026-12-03 03:30:00 CET 15h left coach-backup.timer coach-backup.service"
TIMERS = COACH_TIMER + "\nThu 2026-12-03 00:00:00 CET 12h left logrotate.timer logrotate.service\n"


def proc(stdout: str = "", code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, "")


def fake_systemctl(units: dict[str, str]):
    """units: name -> ActiveState."""
    calls: list[list[str]] = []

    def run(argv):
        calls.append(argv)
        if argv[:2] == ["systemctl", "list-units"]:
            return proc("".join(f"{u} loaded {s} running Coach\n" for u, s in units.items()))
        if argv[:2] == ["systemctl", "show"]:
            u = argv[2]
            return proc(f"ActiveState={units[u]}\nSubState=running\nMemoryCurrent=104857600\n"
                        "MemoryPeak=209715200\nCPUUsageNSec=5000000000\n")  # fmt: skip
        if argv[:2] == ["systemctl", "list-timers"]:
            return proc(TIMERS)
        if argv[0] == "nproc":
            return proc("4\n")
        if argv[:2] == ["docker", "stats"]:
            return proc('{"Name":"blastradius-gateway-1","MemUsage":"50MiB / 256MiB"}\n')
        raise AssertionError(argv)

    return run, calls


def test_parsers_and_g04_estimate() -> None:
    mem = cap.parse_meminfo(MEMINFO)
    assert mem["MemAvailable"] == 3_000_000 * 1024 and mem["SwapTotal"] == 0
    assert cap.parse_proc_stat_cpu(STAT)["steal"] == 2
    assert cap.parse_systemctl_show("ActiveState=active\nX=a=b\n") == {
        "ActiveState": "active", "X": "a=b",
    }  # fmt: skip
    assert cap.g04_rps(20.0) == 11.4
    assert cap.g04_rps(20.0, measured_llm_rps=30.0) == 9.0


def test_coach_snapshot_is_read_only_and_checked() -> None:
    run, calls = fake_systemctl(
        {"coach-backend.service": "active", "coach-backend-backup.timer": "active"}
    )
    snap = cap.coach_snapshot(run)
    assert set(snap["units"]) == {"coach-backend.service", "coach-backend-backup.timer"}
    assert snap["units"]["coach-backend.service"]["MemoryCurrent"] == "104857600"
    assert cap.coach_active(snap)
    verbs = {c[1] for c in calls}
    assert verbs <= {"list-units", "show"}  # never start, stop, restart or edit
    run2, _ = fake_systemctl({"coach-backend.service": "failed"})
    assert not cap.coach_active(cap.coach_snapshot(run2))
    # the real layout (survey 2026-12-02): the backup service is a one-shot that
    # is inactive between timer runs; that is the normal state
    real = {"coach-backend.service": "active", "coach-backend-backup.timer": "active",
            "coach-backend-backup.service": "inactive"}  # fmt: skip
    before = cap.coach_snapshot(fake_systemctl(real)[0])
    assert cap.coach_active(before)
    assert cap.coach_unchanged(before, before)
    stopped = cap.coach_snapshot(fake_systemctl({**real, "coach-backend.service": "inactive"})[0])
    assert not cap.coach_unchanged(before, stopped)
    only_idle = cap.coach_snapshot(fake_systemctl({"coach-backend-backup.service": "inactive"})[0])
    assert not cap.coach_active(only_idle)
    run3, _ = fake_systemctl({})
    assert not cap.coach_active(cap.coach_snapshot(run3))  # no units found

    def broken(argv):
        raise FileNotFoundError("systemctl")

    snap = cap.coach_snapshot(broken)
    assert snap["error"] and not cap.coach_active(snap)


def test_survey_reads_host_state() -> None:
    run, calls = fake_systemctl({"coach-backend.service": "active"})
    files = {
        "/proc/meminfo": MEMINFO,
        "/proc/stat": STAT,
        "/proc/pressure/cpu": "some avg10=0.00",
        "/proc/pressure/memory": "some avg10=0.10",
    }

    def read(path):
        if path not in files:
            raise OSError("no such file")
        return files[path]

    out = cap.survey(run, read, sample_s=0.003, sleep=lambda _: None)
    assert out["nproc"] == "4" and out["memory_bytes"]["MemAvailable"] == 3_000_000 * 1024
    assert out["pressure"]["io"].startswith("unavailable")
    assert out["coach_timers"] == [COACH_TIMER]
    assert out["docker_stats"][0]["Name"] == "blastradius-gateway-1"
    assert out["samples"]["n"] >= 1 and out["samples"]["mem_available_min"] == 3_000_000 * 1024
    assert all(c[0] in ("systemctl", "nproc", "docker") for c in calls)
    assert all(c[:2] != ["docker", "run"] for c in calls)


def test_host_sampler_writes_mem_available(tmp_path: Path) -> None:
    sampler = cap.HostSampler(tmp_path, read=lambda: MEMINFO)
    buf = io.StringIO()
    sampler.sample(buf)
    ts, value = buf.getvalue().strip().split(",")
    assert float(ts) > 0 and int(value) == 3_000_000 * 1024


# --- one recorded headroom run ---------------------------------------------

CONTAINERS = ("gateway", "checker", "retriever", "mock_llm", "redis", "worker", "loadgen")


def make_run(
    root: Path,
    run_id: str,
    fault_name: str,
    rate: float = 30.0,
    throttle: dict[str, float] | None = None,
    changes: list[str] | None = None,
    mem_min: int = 3 * GIB,
    coach: str = "active",
    lag_ms: float = 2.0,
    completeness: float = 1.0,
    oom: str | None = None,
) -> None:
    run_dir, raw = root / run_id, root / ".raw" / run_id
    run_dir.mkdir(parents=True)
    raw.mkdir(parents=True)
    start, end = T0 + 200, T0 + 320
    from blastradius.injector.ground_truth import utc_iso

    gt = {"run_id": run_id, "fault_id": "x", "fault_name": fault_name, "component": "x",
          "fault_type": "x", "params": {}, "inject_issued_at": utc_iso(start),
          "revert_issued_at": utc_iso(end), "injection_verified": True}  # fmt: skip
    (run_dir / "ground_truth.json").write_text(json.dumps(gt))
    unit = {"ActiveState": coach, "MemoryCurrent": "1"}
    coach_snap = {"units": {"coach-backend.service": unit}, "error": None}
    manifest = {
        "load_rps": rate,
        "trace_completeness": {"ratio": completeness},
        "reset": {"coach": coach_snap},
        "checks": {"container_changes": changes or [],
                   "post_run": {"clean": True, "coach": coach_snap}},
    }  # fmt: skip
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    records = [
        RequestRecord(f"q{i}", T0 + i, T0 + i + lag_ms / 1000, 300.0, "200", "c", "p", "benign")
        for i in range(400)
    ]
    write_records(records, run_dir / "requests.csv.gz")
    throttle = throttle or {}
    lines = ["ts,container,nr_periods,nr_throttled,throttled_usec,oom_kill,memory_current,"
             "memory_max,anon,file,slab_reclaimable,slab_unreclaimable"]  # fmt: skip
    for c in CONTAINERS:
        name = f"blastradius-{c}-1"
        share = throttle.get(c, 0.0)
        for t in (start - 1, end + 1):
            usec = int(share * (t - (start - 1)) * 1e6)
            kill = 1 if (oom == c and t > start) else 0
            lines.append(f"{t},{name},100,0,{usec},{kill},100,268435456,50,10,5,1")
    (raw / "cgroup.csv").write_text("\n".join(lines) + "\n")
    (raw / "meminfo.csv").write_text(
        f"ts,mem_available_bytes\n{T0},{3 * GIB}\n{T0 + 2},{mem_min}\n"
    )


NAMES = {"G10": "redis_down", "G07": "retriever_cpu_pressure",
         "G04": "llm_rate_limit_429", "C3": "control_load_spike"}  # fmt: skip


def test_g10_redis_restart_is_allowed_but_others_are_not(tmp_path: Path) -> None:
    make_run(tmp_path, "r_a", NAMES["G10"],
             changes=["blastradius-redis-1: restarted (started a -> b)"])  # fmt: skip
    r = cap.evaluate_run(tmp_path / "r_a", tmp_path / ".raw" / "r_a")
    assert r["condition"] == "G10" and r["passed"], r["rules"]
    make_run(tmp_path, "r_b", NAMES["G10"],
             changes=["blastradius-checker-1: restarted (started a -> b)"])  # fmt: skip
    r = cap.evaluate_run(tmp_path / "r_b", tmp_path / ".raw" / "r_b")
    assert not r["rules"]["1_no_oom_or_restart"]
    make_run(tmp_path, "r_c", NAMES["C3"], oom="worker")
    r = cap.evaluate_run(tmp_path / "r_c", tmp_path / ".raw" / "r_c")
    assert r["oom_kill_increases"] == {"blastradius-worker-1": 1} and not r["passed"]


def test_cpu_injected_container_is_exempt_from_the_throttle_rule(tmp_path: Path) -> None:
    make_run(tmp_path, "r_a", NAMES["G07"], throttle={"retriever": 0.6, "gateway": 0.05})
    r = cap.evaluate_run(tmp_path / "r_a", tmp_path / ".raw" / "r_a")
    assert (
        r["rules"]["2_throttle_le_10pct"] and "blastradius-retriever-1" not in r["throttle_share"]
    )
    assert r["throttle_share"]["blastradius-gateway-1"] == pytest.approx(0.05, abs=0.01)
    make_run(tmp_path, "r_b", NAMES["G04"], throttle={"gateway": 0.2})
    r = cap.evaluate_run(tmp_path / "r_b", tmp_path / ".raw" / "r_b")
    assert not r["rules"]["2_throttle_le_10pct"]
    assert set(r["throttle_over_limit"]) == {"blastradius-gateway-1"}


def test_lag_completeness_memory_and_coach_rules(tmp_path: Path) -> None:
    cases = {
        "r_lag": ({"lag_ms": 80.0}, "3_lag_p99_le_50ms"),
        "r_tc": ({"completeness": 0.98}, "4_trace_completeness_ge_0.99"),
        "r_mem": ({"mem_min": GIB - 1}, "5_mem_available_ge_1gib"),
        "r_coach": ({"coach": "inactive"}, "6_coach_active"),
    }
    for rid, (kw, rule) in cases.items():
        make_run(tmp_path, rid, NAMES["C3"], **kw)
        r = cap.evaluate_run(tmp_path / rid, tmp_path / ".raw" / rid)
        failed = [k for k, ok in r["rules"].items() if not ok]
        assert failed == [rule], (rid, failed)


def _results(rate: float, ok: bool = True, rule5: bool = True, conds=cap.HEADROOM_FAULTS):
    rules = {k: True for k in ("1_no_oom_or_restart", "2_throttle_le_10pct", "3_lag_p99_le_50ms",
                                "4_trace_completeness_ge_0.99", "6_coach_active")}  # fmt: skip
    rules["5_mem_available_ge_1gib"] = rule5
    if not ok:
        rules["2_throttle_le_10pct"] = False
    return [{"load_rps": rate, "condition": c, "rules": dict(rules),
             "injection_verified": True, "passed": ok and rule5} for c in conds]  # fmt: skip


def test_decide_picks_the_highest_passing_rate_or_stops() -> None:
    assert cap.decide(_results(30.0))["decision"] == "load_rate"
    out = cap.decide(_results(30.0, ok=False))
    assert out["decision"] == "run_next" and out["next_rate"] == 20.0
    out = cap.decide(_results(30.0, ok=False) + _results(20.0))
    assert out["decision"] == "load_rate" and out["load_rps"] == 20.0
    assert out["g04_rps_estimate"] == 11.4
    out = cap.decide(_results(30.0, ok=False) + _results(20.0, ok=False) + _results(15.0, ok=False))
    assert out == {**out, "decision": "stop", "reason": "15 rps failed"}
    out = cap.decide(_results(30.0, rule5=False))
    assert out["decision"] == "stop" and "rule 5" in out["reason"]
    out = cap.decide(_results(30.0, conds=("G10", "G07", "G04")))
    assert out["candidates"]["30.0"]["missing_conditions"] == ["C3"]
    assert out["decision"] == "run_next" and out["next_rate"] == 20.0


def test_evaluate_roots_reads_runs_jsonl(tmp_path: Path) -> None:
    root = tmp_path / "headroom-30"
    for i, sid in enumerate(cap.HEADROOM_FAULTS):
        make_run(root, f"r_{i}", NAMES[sid])
    lines = [{"reset_failed": "r_x", "attempt": 1}] + [
        {"run_id": f"r_{i}", "index": i, "ok": True} for i in range(4)
    ]
    (root / "runs.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    report = cap.evaluate_roots([root])
    assert len(report["runs"]) == 4
    assert report["decision"] == "load_rate" and report["load_rps"] == 30.0
