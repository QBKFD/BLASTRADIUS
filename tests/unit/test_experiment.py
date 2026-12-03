from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from blastradius.experiment import run as runner
from blastradius.experiment import schedule as sched
from blastradius.experiment.reset import SERVICES, ResetError, reset
from blastradius.injector.execute import RevertError
from blastradius.injector.interfaces import ContainerState, InjectorContext
from blastradius.loadgen.runner import RequestRecord, write_records
from blastradius.scripts import hostmon

T0 = 1_798_761_600.0  # 2027-01-01T00:00:00Z

# --- schedule -------------------------------------------------------------


def test_schedule_order_and_seeds_depend_only_on_seed() -> None:
    counts = {"F1": 3, "F5": 3, "control": 3}
    a = sched.build_schedule(11, counts, "dev")
    b = sched.build_schedule(11, counts, "dev")
    assert [r.fault_id for r in a] == [r.fault_id for r in b]
    assert [r.load_seed for r in a] == [r.load_seed for r in b]
    assert [r.baseline_extra_s for r in a] == [r.baseline_extra_s for r in b]
    assert {r.run_id for r in a}.isdisjoint({r.run_id for r in b})
    assert sorted(r.fault_id for r in a) == sorted(["F1"] * 3 + ["F5"] * 3 + ["control"] * 3)
    assert [r.fault_id for r in sched.build_schedule(12, counts, "dev")] != [r.fault_id for r in a]
    assert all(0 <= r.baseline_extra_s <= 30 for r in a)


def test_run_ids_are_opaque() -> None:
    rid = sched.new_run_id()
    assert rid.startswith("r_") and len(rid) == 18
    assert all(f not in rid for f in ("F1", "control"))


def test_loadgen_duration_covers_the_timeline() -> None:
    (run,) = sched.fixed_order(3, ["F2"], "debug")
    assert run.pre_incident_s == 150 + run.baseline_extra_s
    assert run.loadgen_duration_s == pytest.approx(run.pre_incident_s + 10 + 120 + 30 + 60)


# --- fakes ----------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = T0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class Containers:
    def __init__(self) -> None:
        self.states = {s: ContainerState("running", None, True) for s in SERVICES}
        self.procs: list[str] = []
        self.calls: list[tuple] = []
        self.start_works = True

    async def stop(self, s):
        self.calls.append(("stop", s))
        self.states[s] = ContainerState("exited", 0, None)

    async def start(self, s):
        self.calls.append(("start", s))
        if self.start_works:
            self.states[s] = ContainerState("running", None, True)

    async def kill(self, s, sig):
        self.calls.append(("kill", s, sig))
        self.states[s] = ContainerState("exited", 137, None)

    async def state(self, s):
        return self.states[s]

    async def exec_detached(self, s, argv):
        self.calls.append(("exec_detached", s, argv))
        self.procs.append(" ".join(argv))

    async def exec(self, s, argv):
        self.calls.append(("exec", s, argv))
        if self.states[s].status != "running":
            return 1
        if argv[0] == "pkill":
            found = any("stress-ng" in p for p in self.procs)
            self.procs = [p for p in self.procs if "stress-ng" not in p]
            return 0 if found else 1
        return 0

    async def top(self, s):
        return ["python -m blastradius.checker", *self.procs]


class Admin:
    def __init__(self, policies) -> None:
        self.mode = {"mode": "none"}
        self.loaded = "h-normal"
        self.policies = policies

    async def llm_set_fault(self, mode):
        self.mode = dict(mode)
        return self.mode

    async def llm_get_fault(self):
        return self.mode

    async def llm_reset(self):
        self.mode = {"mode": "none"}
        return self.mode

    async def checker_reload(self):
        self.loaded = self.policies.sha256(self.policies.current)
        return True

    async def checker_config(self):
        return {"policy_sha256": self.loaded}

    async def healthy(self, service):
        return True


class Policies:
    current = "normal"

    def install(self, name):
        self.current = name

    def sha256(self, name):
        return f"h-{name}"


class Redis:
    def __init__(self, containers) -> None:
        self.c = containers

    async def ping(self):
        return self.c.states["redis"].status == "running"


class Toxiproxy:
    async def clear(self):
        return {"toxics_removed": [], "proxies_enabled": []}


def _ctx():
    containers = Containers()
    policies = Policies()
    return InjectorContext(containers, Admin(policies), policies, Redis(containers)), containers


class Loadgen:
    def __init__(self, tmp: Path, clock: Clock) -> None:
        self.tmp = tmp
        self.clock = clock
        self.spikes: list = []

    def log_path(self, run):
        return self.tmp / f"{run.run_id}.csv.gz"

    async def start(self, run, rate, spike=None):
        self.spikes.append(spike)
        start = self.clock.now() + 0.4
        n = int(run.loadgen_duration_s * 2)  # 2 rps in the fake
        records = [
            RequestRecord(f"q{i}", start + i / 2, start + i / 2, 300.0, "200", "c", "p", "benign")
            for i in range(n)
        ]
        clock, path = self.clock, self.log_path(run)
        end = start + run.loadgen_duration_s

        class Handle:
            async def wait(self):
                if clock.t < end:
                    clock.t = end
                write_records(records, path)
                return {"requests": n}

        return Handle()


class Monitors:
    def __init__(self, out: Path) -> None:
        self.out = out

    def start(self):
        self.out.mkdir(parents=True, exist_ok=True)
        rows = ["0.0 r b swpd free buff cache si so bi bo in cs us sy id wa st"]
        rows += [f"{T0 + i} 1 0 0 1 1 1 0 0 0 0 1 1 5 1 94 0 0" for i in range(800)]
        (self.out / "vmstat.txt").write_text("\n".join(rows) + "\n")
        return self

    def stop(self):
        (self.out / "docker_stats.csv").write_text(
            "ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes\n"
            f"{T0:.3f},blastradius-checker-1,exited,,,\n"
        )


class Exporter:
    def __init__(self, loadgen: Loadgen) -> None:
        self.windows: list[tuple] = []
        self.missing = 0

    async def export(self, run_dir, start, end):
        self.windows.append((start, end))
        records = []
        import blastradius.loadgen.runner as lr

        records = lr.read_records(run_dir / "requests.csv.gz")
        with gzip.open(run_dir / "traces.jsonl.gz", "wt") as f:
            for r in records[self.missing :]:
                payload = {
                    "result": {
                        "resourceSpans": [
                            {
                                "resource": {
                                    "attributes": [
                                        {"key": "service.name", "value": {"stringValue": "gateway"}}
                                    ]
                                },
                                "scopeSpans": [
                                    {"spans": [{"traceId": r.request_id, "spanId": "a", "kind": 2}]}
                                ],
                            }
                        ]
                    }
                }
                f.write(json.dumps(payload) + "\n")
        metrics = [
            {
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {"metric": {"__name__": "up", "job": "gateway"}, "values": [[start, "1"]]}
                    ],
                },
            }
        ]
        (run_dir / "metrics.json.gz").write_bytes(gzip.compress(json.dumps(metrics).encode()))
        return {"traces_written": len(records)}

    async def describe_images(self):
        return {"gateway": "sha256:abc"}

    async def container_states(self):
        return [
            hostmon.ContainerState(f"blastradius-{s}-1", s, "running", "none", "t0", 0, False, 0)
            for s in SERVICES
        ]


def _deps(tmp: Path):
    clock = Clock()
    ctx, containers = _ctx()
    loadgen = Loadgen(tmp, clock)
    deps = runner.RunDeps(
        ctx=ctx,
        toxiproxy=Toxiproxy(),
        loadgen=loadgen,
        monitors=Monitors,
        exporter=Exporter(loadgen),
        git_sha="abc123",
        rate=40.0,
        f3_rps=11.4,
        repo=tmp,
        now=clock.now,
        sleep=clock.sleep,
        monotonic=clock.now,
    )
    return deps, clock, containers


RUN_FILES = {
    "manifest.json", "incident.json", "traces.jsonl.gz", "metrics.json.gz", "host_vmstat.csv",
    "docker_stats.csv", "requests.csv.gz", "ground_truth.json", "injector.log",
}  # fmt: skip


# --- reset ----------------------------------------------------------------


async def test_reset_starts_stopped_services_and_cleans_state() -> None:
    ctx, containers = _ctx()
    clock = Clock()
    containers.states["redis"] = ContainerState("exited", 0, None)
    containers.procs.append("stress-ng --cpu 2")
    ctx.admin.mode = {"mode": "error", "status": 503, "rate": 1.0}
    ctx.policies.install("block_all")
    await ctx.admin.checker_reload()
    info = await reset(ctx, Toxiproxy(), clock.sleep, clock.now)
    assert info["started"] == ["redis"]
    assert ctx.admin.mode == {"mode": "none"}
    assert containers.procs == []
    assert ctx.admin.loaded == "h-normal"
    assert ("exec", "redis", ["redis-cli", "FLUSHALL"]) in containers.calls


async def test_reset_fails_if_a_service_stays_down() -> None:
    ctx, containers = _ctx()
    containers.start_works = False
    containers.states["checker"] = ContainerState("exited", 137, None)
    clock = Clock()
    with pytest.raises(ResetError, match="checker"):
        await reset(ctx, Toxiproxy(), clock.sleep, clock.now, timeout_s=5)


# --- one run --------------------------------------------------------------


@pytest.mark.parametrize("fault_id", ["F5", "F6", "control"])
async def test_run_one_writes_the_recording(tmp_path: Path, fault_id: str) -> None:
    deps, _, _ = _deps(tmp_path)
    (run,) = sched.fixed_order(5, [fault_id], "debug")
    result = await runner.run_one(run, tmp_path / "rec", deps)

    run_dir = tmp_path / "rec" / run.run_id
    assert {p.name for p in run_dir.iterdir()} == RUN_FILES
    gt = json.loads((run_dir / "ground_truth.json").read_text())
    incident = json.loads((run_dir / "incident.json").read_text())
    assert incident == {"incident_time": gt["inject_issued_at"]}  # D-120
    assert gt["injection_verified"] is True
    expected_fault = "none" if fault_id == "control" else fault_id
    assert gt["fault_id"] == expected_fault

    hold = runner.parse_utc(gt["revert_issued_at"]) - runner.parse_utc(gt["inject_confirmed_at"])
    assert hold == pytest.approx(120.0)
    inject = runner.parse_utc(gt["inject_issued_at"])

    manifest = json.loads((run_dir / "manifest.json").read_text())
    for key in ("run_id", "git_sha", "image_digests", "config_hashes", "seeds", "load_rps",
                "scrape_interval_s", "loadgen_timeout_s", "phases", "trace_completeness",
                "flags"):  # fmt: skip
        assert key in manifest, key
    assert manifest["label"] == "debug"
    assert manifest["loadgen_timeout_s"] == 15.0
    phases = manifest["phases"]
    assert phases["settle_end"] == pytest.approx(phases["run_start"] + 30)
    assert inject - phases["run_start"] == pytest.approx(run.pre_incident_s - 0.4, abs=0.01)
    recovery_end = runner.parse_utc(gt["revert_confirmed_at"]) + 60
    assert phases["export_end"] >= recovery_end
    assert manifest["trace_completeness"]["ratio"] == 1.0 and manifest["flags"] == []
    text = json.dumps(manifest)
    for word in ("F5", "F6", "checker_crash", "checker_bad_config", "unavailable",
                 "misconfiguration", "fault"):  # fmt: skip
        assert word not in text, word
    assert result.ok

    vm = (run_dir / "host_vmstat.csv").read_text().splitlines()
    assert vm[0].startswith("ts,r,b,") and len(vm) == 800  # header + 799 (first dropped)
    assert not (run_dir / "raw").exists()
    assert (tmp_path / "rec" / ".raw" / run.run_id / "vmstat.txt").exists()


async def test_run_one_flags_low_trace_completeness(tmp_path: Path) -> None:
    deps, _, _ = _deps(tmp_path)
    deps.exporter.missing = 50
    (run,) = sched.fixed_order(5, ["F1"], "debug")
    result = await runner.run_one(run, tmp_path / "rec", deps)
    manifest = json.loads((result.run_dir / "manifest.json").read_text())
    assert manifest["trace_completeness"]["below_threshold"] is True
    assert manifest["flags"] == ["trace_completeness_below_0.99"]
    assert result.ok is False


async def test_run_one_stops_on_failed_revert(tmp_path: Path) -> None:
    deps, _, containers = _deps(tmp_path)
    (run,) = sched.fixed_order(5, ["F5"], "debug")

    async def no_start(s):
        containers.calls.append(("start", s))

    containers.start = no_start
    with pytest.raises(RevertError):
        await runner.run_one(run, tmp_path / "rec", deps)
    run_dir = tmp_path / "rec" / run.run_id
    gt = json.loads((run_dir / "ground_truth.json").read_text())
    assert gt["revert_confirmed_at"] is None
    assert "runner stops" in (run_dir / "injector.log").read_text()


def test_fits_before_deadline() -> None:
    (run,) = sched.fixed_order(1, ["F1"], "debug")
    total = run.loadgen_duration_s + sched.EXPORT_WAIT_S + runner.OVERHEAD_S
    assert runner.fits_before(run, 0.0, total)
    assert not runner.fits_before(run, 1.0, total)
    assert runner.fits_before(run, 1e9, None)


def test_server_lock_is_exclusive(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    with (
        runner.server_lock(lock),
        pytest.raises(TimeoutError),
        runner.server_lock(lock, timeout_s=0.2, poll_s=0.05),
    ):
        pass
    with runner.server_lock(lock, timeout_s=0.2):
        pass


async def test_reset_restarts_jaeger_first_when_asked() -> None:
    ctx, containers = _ctx()
    clock = Clock()
    order = []

    async def restart():
        order.append("jaeger")

    orig = containers.state

    async def state(s):
        order.append("state")
        return await orig(s)

    containers.state = state
    info = await reset(ctx, Toxiproxy(), clock.sleep, clock.now, restart_jaeger=restart)
    assert info["jaeger_restarted"] is True
    assert order[0] == "jaeger"
    info = await reset(ctx, Toxiproxy(), clock.sleep, clock.now)
    assert info["jaeger_restarted"] is False


async def test_run_one_stops_monitors_once_on_error(tmp_path: Path) -> None:
    deps, _, _ = _deps(tmp_path)
    stops = []

    class CountingMonitors(Monitors):
        def stop(self):
            stops.append(1)
            super().stop()

    async def boom(*a, **k):
        raise RuntimeError("export failed")

    deps.monitors = CountingMonitors
    deps.exporter.export = boom
    (run,) = sched.fixed_order(5, ["F1"], "debug")
    with pytest.raises(RuntimeError, match="export failed"):
        await runner.run_one(run, tmp_path / "rec", deps)
    assert stops == [1]
    assert "run aborted" in (tmp_path / "rec" / run.run_id / "injector.log").read_text()


def test_memory_peaks_from_docker_stats(tmp_path: Path) -> None:
    path = tmp_path / "docker_stats.csv"
    path.write_text(
        "ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes\n"
        f"1.000,blastradius-gateway-1,running,10.00,{100 * 2**20},{256 * 2**20}\n"
        f"1.000,blastradius-redis-1,running,1.00,{20 * 2**20},{128 * 2**20}\n"
        "3.000,blastradius-redis-1,exited,,,\n"
        f"3.000,blastradius-gateway-1,running,12.00,{150 * 2**20},{256 * 2**20}\n"
    )
    out = runner.memory_peaks(path)
    assert out["memory_peak_mib"] == {"blastradius-gateway-1": 150.0, "blastradius-redis-1": 20.0}
    assert out["memory_total_peak_mib"] == 150.0  # sample at 3.0 s: 150 + nothing for redis


def test_run_manifest_reports_memory_peaks(tmp_path: Path) -> None:
    import asyncio

    deps, _, _ = _deps(tmp_path)
    (run,) = sched.fixed_order(5, ["control"], "debug")
    result = asyncio.run(runner.run_one(run, tmp_path / "rec", deps))
    checks = json.loads((result.run_dir / "manifest.json").read_text())["checks"]
    assert "memory_peak_mib" in checks and "memory_total_peak_mib" in checks


def _key_paths(obj, prefix="") -> set[str]:
    if isinstance(obj, dict):
        out = set()
        for k, v in obj.items():
            out |= {f"{prefix}{k}"} | _key_paths(v, f"{prefix}{k}.")
        return out
    return set()


def test_fault_and_control_runs_same_manifest_keys_and_timing(tmp_path: Path) -> None:
    """D-163: a fault run and a control run with the same seed differ in no manifest
    key and in no timing a method can read (settle marker relative to incident)."""
    import asyncio

    from blastradius.rca.recording import load_incident_time, load_run_meta

    results = {}
    for fault in ("F5", "control"):
        deps, _, _ = _deps(tmp_path / fault)
        (run,) = sched.fixed_order(9, [fault], "dev")
        results[fault] = asyncio.run(runner.run_one(run, tmp_path / fault / "rec", deps))
    m = {k: json.loads((r.run_dir / "manifest.json").read_text()) for k, r in results.items()}
    assert _key_paths(m["F5"]) - {"checks.container_changes"} == _key_paths(m["control"]) - {
        "checks.container_changes"
    }
    rel = {}
    for k, r in results.items():
        meta = load_run_meta(r.run_dir)
        rel[k] = (meta.settle_end - load_incident_time(r.run_dir), meta.loadgen_timeout_s)
    assert rel["F5"][0] == pytest.approx(rel["control"][0], abs=0.01)
    assert rel["F5"][1] == rel["control"][1]


async def test_reset_waits_for_proxies_then_passes() -> None:
    ctx, _ = _ctx()
    clock = Clock()
    calls = []

    async def probe():
        calls.append(clock.t)
        return {"redis": len(calls) >= 4, "checker": True}

    info = await reset(ctx, Toxiproxy(), clock.sleep, clock.now, probe_proxies=probe)
    assert len(calls) == 4
    assert info["proxies_answered_after_s"] == pytest.approx(3.0)


async def test_reset_fails_if_a_proxy_never_answers() -> None:
    ctx, _ = _ctx()
    clock = Clock()

    async def probe():
        return {"redis": False, "checker": True}

    with pytest.raises(ResetError, match="redis"):
        await reset(ctx, Toxiproxy(), clock.sleep, clock.now, probe_proxies=probe)
    assert clock.t - T0 >= 120.0


async def test_probe_script_against_local_servers() -> None:
    import asyncio
    import sys

    from blastradius.experiment.server import PROBE_SCRIPT

    async def redis_like(reader, writer):
        await reader.read(64)
        writer.write(b"+PONG\r\n")
        await writer.drain()
        writer.close()

    async def http_ok(reader, writer):
        await reader.read(256)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    async def silent(reader, writer):
        await asyncio.sleep(5)

    servers = [await asyncio.start_server(h, "127.0.0.1", 0) for h in (redis_like, http_ok, silent)]
    ports = [s.sockets[0].getsockname()[1] for s in servers]
    targets = json.dumps([["redis", ports[0]], ["gateway", ports[1]], ["checker", ports[2]]])
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", PROBE_SCRIPT, targets, "127.0.0.1", stdout=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate()
    for s in servers:
        s.close()
    assert json.loads(out) == {"redis": True, "gateway": True, "checker": False}


async def test_run_batch_reruns_a_failed_reset_with_the_same_seed(
    tmp_path: Path, monkeypatch
) -> None:
    import contextlib

    calls = []

    async def fake_run_one(run, root, deps):
        calls.append(run)
        (root / run.run_id).mkdir()
        (root / run.run_id / "injector.log").write_text("reset start\n")
        if len(calls) == 1:
            raise ResetError("toxiproxy proxies not answering after 120 s: ['redis']")
        from blastradius.injector.ground_truth import GroundTruth

        gt = GroundTruth(run.run_id, "F1", "llm_outage_503", "easy", "mock_llm", "error_responses")
        return runner.RunResult(run.run_id, root / run.run_id, gt, {}, True)

    @contextlib.asynccontextmanager
    async def make_deps():
        yield None

    monkeypatch.setattr(runner, "run_one", fake_run_one)
    runs = sched.fixed_order(3, ["F1"], "dev")
    results = await runner.run_batch(runs, tmp_path / "rec", make_deps, None, tmp_path / "lock")
    assert len(calls) == 2 and len(results) == 1
    first, second = calls
    assert (first.load_seed, first.baseline_extra_s) == (second.load_seed, second.baseline_extra_s)
    assert first.run_id != second.run_id
    assert (tmp_path / "rec" / ".reset-failed" / first.run_id / "injector.log").exists()
    lines = (tmp_path / "rec" / "runs.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["reset_failed"] == first.run_id
    assert json.loads(lines[1])["run_id"] == second.run_id


def test_label_seed_guard() -> None:
    runner.check_label_seed("dev", 10001)
    runner.check_label_seed("debug", 907)
    runner.check_label_seed("test", 20001, frozen=True)
    for label, seed in (("dev", 905), ("dev", 20001), ("test", 20001), ("debug", 10001)):
        with pytest.raises(SystemExit):
            runner.check_label_seed(label, seed)
    for seed in (10001, 907, 30000):
        with pytest.raises(SystemExit):
            runner.check_label_seed("test", seed, frozen=True)


def test_is_frozen_needs_tag_ancestor_and_clean_tree(tmp_path: Path) -> None:
    import subprocess

    from blastradius.experiment import server

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("1\n")
    git("add", "a.txt")
    git("commit", "-qm", "one")
    assert not server.is_frozen(tmp_path, "v-freeze")
    git("tag", "v-freeze")
    assert server.is_frozen(tmp_path, "v-freeze")
    (tmp_path / "a.txt").write_text("2\n")
    assert not server.is_frozen(tmp_path, "v-freeze")
    git("commit", "-qam", "two")
    assert server.is_frozen(tmp_path, "v-freeze")


def test_counts_schedule_is_seeded_and_written(tmp_path: Path) -> None:
    counts = runner.parse_counts("F1=5,F2=5,F3=5,F4=5,F5=5,F6=5,control=5")
    assert sum(counts.values()) == 35
    runs = sched.build_schedule(10001, counts, "dev")
    again = sched.build_schedule(10001, counts, "dev")
    assert [r.fault_id for r in runs] == [r.fault_id for r in again]
    path = runner.write_schedule(runs, tmp_path, 10001)
    data = json.loads(path.read_text())
    assert len(data) == 35 and path.parent.name == ".schedule"


# --- v0.2 hooks (D-176) ---------------------------------------------------


async def test_v02_hooks_spike_reset_and_post_run(tmp_path: Path) -> None:
    from blastradius.v02.faults import LoadSpikeDecoy

    deps, _, _ = _deps(tmp_path)
    resets: list[int] = []

    async def reset_fn():
        resets.append(1)
        return {"v02": True}

    async def post_run():
        return {"clean": False, "netem_left": True}

    deps.fault_for = lambda run: LoadSpikeDecoy()
    deps.reset_fn = reset_fn
    deps.post_run = post_run
    (run,) = sched.fixed_order(3, ["C3"], "debug")
    result = await runner.run_one(run, tmp_path / "rec", deps)
    assert resets == [1]
    spike = deps.loadgen.spikes[0]
    assert spike == {"start_s": round(run.pre_incident_s, 3), "factor": 1.5, "duration_s": 60.0}
    assert result.ground_truth.fault_id == "none"
    assert result.ground_truth.params["decoy"] == "load_spike"
    assert result.checks["post_run"]["netem_left"] and not result.ok
    manifest = json.loads((tmp_path / "rec" / run.run_id / "manifest.json").read_text())
    assert manifest["reset"] == {"v02": True}


async def test_probe_script_sends_ping_to_every_v02_redis_proxy() -> None:
    """The D-164 probe must speak Redis to every proxy in front of redis; v0.2
    names them gw_redis, retriever_redis and worker_redis (headroom run,
    2026-12-02: the reset failed because they got an HTTP request)."""
    import asyncio
    import sys

    from blastradius.experiment.server import PROBE_SCRIPT
    from blastradius.v02 import topology

    async def strict_redis(reader, writer):
        data = await reader.read(64)
        if b"PING" in data:
            writer.write(b"+PONG\r\n")
            await writer.drain()
        writer.close()

    names = ["redis", *topology.proxies_to("redis")]
    servers = [await asyncio.start_server(strict_redis, "127.0.0.1", 0) for _ in names]
    targets = json.dumps(
        [[n, s.sockets[0].getsockname()[1]] for n, s in zip(names, servers, strict=True)]
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", PROBE_SCRIPT, targets, "127.0.0.1", stdout=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate()
    for s in servers:
        s.close()
    assert json.loads(out) == dict.fromkeys(names, True)
