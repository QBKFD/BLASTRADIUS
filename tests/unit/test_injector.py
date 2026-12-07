from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from blastradius.checker.app import CheckerSettings
from blastradius.checker.app import create_apps as checker_apps
from blastradius.injector import faults as F
from blastradius.injector.clients import FilePolicyStore, HttpAdmin
from blastradius.injector.execute import RevertError, execute
from blastradius.injector.ground_truth import GroundTruth, utc_iso
from blastradius.injector.interfaces import ContainerState, InjectorContext
from blastradius.mock_llm.app import MockLlmSettings
from blastradius.mock_llm.app import create_apps as llm_apps

ROOT = Path(__file__).resolve().parents[2]
POLICY_SRC = ROOT / "deploy" / "checker"

GT_KEYS = [
    "run_id", "fault_id", "fault_name", "difficulty", "component", "fault_type", "params",
    "inject_issued_at", "inject_confirmed_at", "revert_issued_at", "revert_confirmed_at",
    "injection_verified", "injector_git_sha",
]  # fmt: skip


class FakeContainers:
    def __init__(self) -> None:
        self.states = {s: ContainerState("running", None, True) for s in ("redis", "checker")}
        self.procs: dict[str, list[str]] = {"checker": ["python -m blastradius.checker"]}
        self.calls: list[tuple] = []
        self.start_works = True

    async def stop(self, service: str) -> None:
        self.calls.append(("stop", service))
        self.states[service] = ContainerState("exited", 0, None)

    async def start(self, service: str) -> None:
        self.calls.append(("start", service))
        if self.start_works:
            self.states[service] = ContainerState("running", None, True)

    async def kill(self, service: str, signal: str) -> None:
        self.calls.append(("kill", service, signal))
        self.states[service] = ContainerState("exited", 137 if signal == "KILL" else 143, None)

    async def state(self, service: str) -> ContainerState:
        return self.states[service]

    async def exec_detached(self, service: str, argv: list[str]) -> None:
        self.calls.append(("exec_detached", service, argv))
        self.procs[service].append(" ".join(argv))

    async def exec(self, service: str, argv: list[str]) -> int:
        self.calls.append(("exec", service, argv))
        if argv[0] == "pkill":
            self.procs[service] = [p for p in self.procs[service] if argv[1] not in p]
        return 0

    async def top(self, service: str) -> list[str]:
        return list(self.procs[service])


class FakeRedis:
    def __init__(self, containers: FakeContainers) -> None:
        self.containers = containers

    async def ping(self) -> bool:
        return self.containers.states["redis"].status == "running"


class HostRouter(httpx.AsyncBaseTransport):
    def __init__(self, apps: dict) -> None:
        self.transports = {h: httpx.ASGITransport(app=a) for h, a in apps.items()}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.transports[request.url.host].handle_async_request(request)


class FakeTime:
    def __init__(self) -> None:
        self.t = 1_767_225_600.0  # 2026-01-01T00:00:00Z
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def system(tmp_path: Path):
    runtime = tmp_path / "runtime" / "checker"
    policies = FilePolicyStore(POLICY_SRC, runtime)
    policies.install("normal")
    _, checker_admin, checker_state = checker_apps(
        CheckerSettings(policy_path=str(policies.runtime_file), cpu_iterations=1)
    )
    _, llm_admin, llm_state = llm_apps(MockLlmSettings())
    gateway_health = httpx.Response(200, json={"status": "ok"})

    async def gw(_request):
        return gateway_health

    router = HostRouter({"checker-admin": checker_admin, "llm-admin": llm_admin})
    router.transports["gateway"] = httpx.MockTransport(gw)
    client = httpx.AsyncClient(transport=router)
    admin = HttpAdmin(
        client,
        checker_admin="http://checker-admin",
        llm_admin="http://llm-admin",
        health_urls={"gateway": "http://gateway/healthz"},
    )
    containers = FakeContainers()
    ctx = InjectorContext(containers, admin, policies, FakeRedis(containers))
    return ctx, containers, checker_state, llm_state, policies


async def _cycle(fault: F.Fault, ctx: InjectorContext) -> None:
    assert not await fault.verify(ctx)
    await fault.inject(ctx)
    assert await fault.verify(ctx)
    assert not await fault.verify_reverted(ctx)
    await fault.revert(ctx)
    assert await fault.verify_reverted(ctx)


async def test_f1_llm_outage(system) -> None:
    ctx, _, _, llm_state, _ = system
    fault = F.LlmOutage503()
    await fault.inject(ctx)
    assert llm_state.mode.mode == "error" and llm_state.mode.status == 503
    await fault.revert(ctx)
    assert llm_state.mode.mode == "none"


async def test_f1_and_f3_full_cycle(system) -> None:
    ctx, *_ = system
    await _cycle(F.LlmOutage503(), ctx)
    await _cycle(F.LlmRateLimit429(rps=4.2), ctx)


async def test_f3_params_read_back(system) -> None:
    ctx, _, _, llm_state, _ = system
    fault = F.LlmRateLimit429(rps=4.2)
    await fault.inject(ctx)
    assert llm_state.mode.rps == 4.2 and llm_state.mode.retry_after_s == 1


async def test_f2_redis_down(system) -> None:
    ctx, containers, *_ = system
    await _cycle(F.RedisDown(), ctx)
    assert containers.calls == [("stop", "redis"), ("start", "redis")]


async def test_f4_cpu_pressure(system) -> None:
    ctx, containers, *_ = system
    await _cycle(F.CheckerCpuPressure(duration_s=120), ctx)
    argv = containers.calls[0][2]
    assert argv == ["stress-ng", "--cpu", "2", "--timeout", "150s", "--temp-path", "/tmp"]
    assert containers.calls[1] == ("exec", "checker", ["pkill", "stress-ng"])


async def test_f5_checker_crash(system) -> None:
    ctx, containers, *_ = system
    await _cycle(F.CheckerCrash(), ctx)
    assert containers.calls[0] == ("kill", "checker", "KILL")


async def test_f5_wrong_exit_code_not_verified(system) -> None:
    ctx, containers, *_ = system
    await containers.stop("checker")  # exit code 0, not a SIGKILL
    assert not await F.CheckerCrash().verify(ctx)


async def test_f6_bad_config_against_real_checker(system) -> None:
    ctx, _, checker_state, _, policies = system
    fault = F.CheckerBadConfig()
    await _cycle(fault, ctx)
    assert checker_state.policy_sha256 == policies.sha256("normal")
    await fault.inject(ctx)
    assert checker_state.policy.threshold == 0.0
    assert checker_state.policy_sha256 == policies.sha256("block_all")


def test_policy_store_is_atomic_replace(tmp_path: Path) -> None:
    store = FilePolicyStore(POLICY_SRC, tmp_path / "rt")
    store.install("normal")
    store.install("block_all")
    assert store.runtime_file.read_bytes() == (POLICY_SRC / "policy_block_all.yaml").read_bytes()
    assert [p.name for p in (tmp_path / "rt").iterdir()] == ["policy.yaml"]  # no temp left


def test_catalog_matches_faults_md() -> None:
    cat = F.catalog(f3_rps=5.0)
    rows = {
        "F1": ("llm_outage_503", "easy", "mock_llm", "error_responses"),
        "F2": ("redis_down", "easy", "redis", "unavailable"),
        "F3": ("llm_rate_limit_429", "propagating", "mock_llm", "rate_limited"),
        "F4": ("checker_cpu_pressure", "propagating", "checker", "cpu_saturation"),
        "F5": ("checker_crash", "silent/misleading", "checker", "unavailable"),
        "F6": ("checker_bad_config", "silent/misleading", "checker", "misconfiguration"),
        "none": ("none", "none", "none", "none"),
    }
    for fid, row in rows.items():
        f = cat[fid]
        assert (f.fault_name, f.difficulty, f.component, f.fault_type) == row
    table = {}
    for line in (ROOT / "docs" / "FAULTS.md").read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 6 and cells[0].startswith("F") and cells[0][1:].isdigit():
            table[cells[0]] = tuple(cells[1:5])
    assert table == {k: v for k, v in rows.items() if k != "none"}


async def test_execute_timeline_and_record(system, tmp_path: Path) -> None:
    ctx, *_ = system
    t = FakeTime()
    record = await execute(
        F.LlmOutage503(), ctx, "r_abc", 120, "deadbeef",
        now=t.now, sleep=t.sleep, monotonic=t.now,
    )  # fmt: skip
    assert record.injection_verified
    assert record.inject_issued_at == "2026-01-01T00:00:00.000000Z"
    assert record.inject_confirmed_at == "2026-01-01T00:00:00.000000Z"
    assert record.revert_issued_at == "2026-01-01T00:02:00.000000Z"
    assert record.revert_confirmed_at == "2026-01-01T00:02:00.000000Z"
    path = record.write(tmp_path / "r_abc")
    data = json.loads(path.read_text())
    assert list(data) == GT_KEYS
    assert data["component"] == "mock_llm" and data["params"]["status"] == 503


async def test_execute_unverified_injection_recorded(system) -> None:
    ctx, *_ = system

    class NeverVerifies(F.CheckerCrash):
        async def verify(self, ctx) -> bool:
            return False

    t = FakeTime()
    record = await execute(
        NeverVerifies(), ctx, "r_x", 120, "sha",
        now=t.now, sleep=t.sleep, monotonic=t.now, verify_timeout_s=1.0,
    )  # fmt: skip
    assert record.injection_verified is False
    assert record.inject_confirmed_at is None
    assert record.revert_confirmed_at is not None


async def test_execute_failed_revert_raises_with_record(system) -> None:
    ctx, containers, *_ = system
    containers.start_works = False
    t = FakeTime()
    with pytest.raises(RevertError) as info:
        await execute(
            F.CheckerCrash(), ctx, "r_y", 120, "sha",
            now=t.now, sleep=t.sleep, monotonic=t.now, revert_timeout_s=2.0,
        )  # fmt: skip
    assert info.value.record.revert_confirmed_at is None
    assert info.value.record.injection_verified is True


async def test_control_run_record(system) -> None:
    ctx, containers, *_ = system
    t = FakeTime()
    record = await execute(F.Control(), ctx, "r_c", 120, "sha", now=t.now, sleep=t.sleep)
    assert (record.fault_id, record.component, record.fault_type) == ("none", "none", "none")
    assert containers.calls == []


def test_utc_iso() -> None:
    assert utc_iso(1_767_225_600.12) == "2026-01-01T00:00:00.120000Z"
    assert utc_iso(None) is None
    assert GroundTruth("r", "F1", "n", "easy", "c", "t").to_json().endswith("\n")


async def test_exec_redis_probe() -> None:
    from blastradius.injector.clients import ExecRedisProbe

    class Containers(FakeContainers):
        async def exec(self, service: str, argv: list[str]) -> int:
            if self.states[service].status != "running":
                raise RuntimeError("container not running")
            return 0

    containers = Containers()
    probe = ExecRedisProbe(containers)
    assert await probe.ping() is True
    await containers.stop("redis")
    assert await probe.ping() is False


async def test_execute_reverts_when_verify_raises(system) -> None:
    ctx, containers, *_ = system

    class VerifyRaises(F.CheckerCpuPressure):
        async def verify(self, ctx) -> bool:
            raise RuntimeError("docker top failed")

    t = FakeTime()
    with pytest.raises(RuntimeError, match="docker top failed"):
        await execute(VerifyRaises(), ctx, "r_z", 120, "sha", now=t.now, sleep=t.sleep,
                      monotonic=t.now)  # fmt: skip
    assert ("exec", "checker", ["pkill", "stress-ng"]) in containers.calls
    assert not any("stress-ng" in p for p in containers.procs["checker"])
