"""v0.2 fault catalog and its clients, with fakes (no docker, no server)."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import httpx
import pytest

from blastradius.injector.docker import CommandResult, ComposeControl
from blastradius.injector.execute import execute
from blastradius.injector.interfaces import ContainerState
from blastradius.v02 import faults as F
from blastradius.v02.clients import (
    SOURCE_FILES,
    FileStore,
    HttpAdmin,
    NetnsError,
    SidecarTc,
    ToxiproxyToxics,
    qdisc_check,
)

ROOT = Path(__file__).resolve().parents[2]
VOCAB_COMPONENTS = {"gateway", "checker", "retriever", "mock_llm", "redis", "worker", "none"}
VOCAB_TYPES = {
    "unavailable", "error_responses", "rate_limited", "cpu_saturation", "memory_saturation",
    "added_latency", "network_loss", "misconfiguration", "none",
}  # fmt: skip


class FakeContainers:
    def __init__(self) -> None:
        names = ("gateway", "checker", "retriever", "mock_llm", "redis", "worker")
        self.states = {s: ContainerState("running", None, True) for s in names}
        self.procs: dict[str, list[str]] = {}
        self.calls: list[tuple] = []

    async def stop(self, s):
        self.calls.append(("stop", s))
        self.states[s] = ContainerState("exited", 0, None)

    async def start(self, s):
        self.calls.append(("start", s))
        self.states[s] = ContainerState("running", None, True)

    async def kill(self, s, sig):
        self.calls.append(("kill", s, sig))
        self.states[s] = ContainerState("exited", 137, None)

    async def restart(self, s, timeout_s):
        self.calls.append(("restart", s, timeout_s))

    async def state(self, s):
        return self.states[s]

    async def exec_detached(self, s, argv):
        self.calls.append(("exec_d", s, argv[0]))
        self.procs.setdefault(s, []).append(" ".join(argv))

    async def exec(self, s, argv):
        self.calls.append(("exec", s, argv[0]))
        if argv[:2] == ["pkill", "stress-ng"]:
            self.procs[s] = [p for p in self.procs.get(s, []) if "stress-ng" not in p]
        return 0

    async def top(self, s):
        return self.procs.get(s, [])


class FakeFiles:
    def __init__(self) -> None:
        self.installed = {"gateway": "normal", "checker": "normal", "retriever": "normal"}

    def install(self, kind, name):
        self.installed[kind] = name

    def sha256(self, kind, name):
        return f"{kind}:{name}"


class FakeAdmin:
    def __init__(self, files: FakeFiles, containers: FakeContainers) -> None:
        self.files = files
        self.containers = containers
        self.loaded = dict(files.installed)
        self.llm = {"mode": "none"}
        self.checker = {"mode": "none"}
        self.ballast = {"mode": "none", "fraction": None}

    async def get(self, service, path):
        if path == "/admin/config":
            key = {
                "gateway": "config_sha256",
                "retriever": "index_sha256",
                "checker": "policy_sha256",
            }[service]
            return {key: f"{service}:{self.loaded[service]}"}
        if service == "mock_llm":
            return self.llm
        if service == "checker":
            return self.checker
        if service == "worker":
            return self.ballast
        raise AssertionError(path)

    async def post(self, service, path, body=None):
        if path == "/admin/reload":
            self.loaded[service] = self.files.installed[service]
        elif service == "mock_llm":
            self.llm = dict(body) if path == "/admin/fault" else {"mode": "none"}
        elif service == "checker":
            self.checker = (
                {**body, "on_periods": [[1.0, 11.0]]} if path == "/admin/fault" else
                {"mode": "none"}
            )  # fmt: skip
        elif service == "worker":
            self.ballast = (
                {"mode": "ballast", **body} if path == "/admin/ballast" else
                {"mode": "none", "fraction": None}
            )  # fmt: skip
        return {}

    async def healthy(self, service):
        return self.containers.states[service].status == "running"


class FakeToxics:
    def __init__(self) -> None:
        self.toxics: dict[str, dict] = {}

    async def add(self, proxy, name, toxic_type, attributes):
        self.toxics.setdefault(proxy, {})[name] = (toxic_type, attributes)

    async def remove(self, proxy, name):
        del self.toxics[proxy][name]

    async def names(self, proxy):
        return list(self.toxics.get(proxy, {}))


class FakeNetns:
    def __init__(self) -> None:
        self.qd: dict[str, str] = {}

    async def add_netem_loss(self, service, loss_pct):
        self.qd[service] = f"qdisc netem 8001: root refcnt 2 limit 1000 loss {loss_pct:g}%"

    async def delete_root_qdisc(self, service):
        self.qd.pop(service)

    async def qdiscs(self, service):
        return self.qd.get(service, "qdisc noqueue 0: root refcnt 2")


class FakeToxiproxyApi:
    def __init__(self) -> None:
        self.cleared = 0

    async def clear(self):
        self.cleared += 1
        return {"toxics_removed": [], "proxies_enabled": []}


class FakeRedis:
    def __init__(self, containers: FakeContainers) -> None:
        self.containers = containers

    async def ping(self):
        return self.containers.states["redis"].status == "running"


def make_ctx() -> F.V02Context:
    c = FakeContainers()
    files = FakeFiles()
    return F.V02Context(c, FakeAdmin(files, c), files, FakeToxics(), FakeNetns(), FakeRedis(c))


async def no_sleep(_: float) -> None:
    return None


def test_catalog_ids_labels_and_balance() -> None:
    cat = F.catalog(g04_rps=6.0)
    assert list(cat) == list(F.ALL_IDS) and len(cat) == 18
    assert len(F.SCHEDULE_IDS) == 12 and set(F.SCHEDULE_IDS) <= set(F.ALL_IDS)
    scheduled = [cat[i] for i in F.SCHEDULE_IDS if cat[i].fault_id != "none"]
    assert Counter(f.component for f in scheduled) == {
        "mock_llm": 2, "retriever": 2, "redis": 2, "checker": 1, "worker": 1, "gateway": 1,
    }  # fmt: skip
    for f in cat.values():
        assert f.component in VOCAB_COMPONENTS and f.fault_type in VOCAB_TYPES
    faults = [f for f in cat.values() if f.fault_id != "none"]
    assert len(faults) == 15
    assert Counter(f.component for f in faults) == {
        "retriever": 5, "mock_llm": 4, "redis": 2, "worker": 2, "checker": 1, "gateway": 1,
    }  # fmt: skip
    controls = [f for f in cat.values() if f.fault_id == "none"]
    assert [c.params["decoy"] for c in controls] == ["plain", "restart", "load_spike"]
    assert all(c.component == "none" for c in controls)
    assert cat["G06"].params["proxies"] == ["checker_retriever", "worker_retriever"]
    assert cat["C3"].load_spike == {"factor": 1.5, "duration_s": 60.0}


@pytest.mark.parametrize("sid", F.ALL_IDS)
async def test_every_condition_injects_verifies_and_reverts(sid: str) -> None:
    ctx = make_ctx()
    fault = F.catalog(g04_rps=6.0)[sid]
    gt = await execute(fault, ctx, "r_x", 0.0, "sha", sleep=no_sleep)
    assert gt.injection_verified, sid
    assert gt.revert_confirmed_at is not None
    # back to normal
    assert ctx.admin.llm == {"mode": "none"} and ctx.admin.checker == {"mode": "none"}
    assert ctx.admin.ballast["mode"] == "none"
    assert ctx.files.installed == {"gateway": "normal", "checker": "normal", "retriever": "normal"}
    assert all(not v for v in ctx.toxics.toxics.values())
    assert "netem" not in await ctx.netns.qdiscs("redis")
    assert all(st.status == "running" for st in ctx.containers.states.values())


async def test_g12_records_on_periods_and_g11_uses_netem() -> None:
    ctx = make_ctx()
    gt = await execute(F.catalog(6.0)["G12"], ctx, "r_x", 0.0, "sha", sleep=no_sleep)
    assert gt.params["on_periods"] == [[1.0, 11.0]]
    g11 = F.catalog(6.0)["G11"]
    await g11.inject(ctx)
    assert await g11.verify(ctx)
    assert "loss 10%" in await ctx.netns.qdiscs("redis")


async def test_worker_memory_revert_restarts_an_oom_killed_worker() -> None:
    ctx = make_ctx()
    fault = F.catalog(6.0)["G14"]
    await fault.inject(ctx)
    ctx.containers.states["worker"] = ContainerState("exited", 137, None)
    await fault.revert(ctx)
    assert ("start", "worker") in ctx.containers.calls


# --- clients -------------------------------------------------------------


def runner_for(responses: dict[tuple, CommandResult], calls: list):
    async def run(argv):
        calls.append(argv)
        for prefix, res in responses.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return res
        return CommandResult(0, "", "")

    return run


class SidecarContainers:
    def __init__(self, status: str = "running") -> None:
        self.status = status

    async def state(self, service):
        return ContainerState(self.status, None, True)

    async def container_id(self, service):
        return "abc123"


async def test_sidecar_tc_argv() -> None:
    calls: list = []
    run = runner_for({("docker", "run"): CommandResult(0, "qdisc netem 1: root loss 10%\n", "")},
                     calls)  # fmt: skip
    tc = SidecarTc(SidecarContainers(), runner=run)
    await tc.add_netem_loss("redis", 10.0)
    assert calls[-1] == [
        "docker", "run", "--rm", "--network", "container:abc123", "--cap-add", "NET_ADMIN",
        "--user", "0", "--entrypoint", "tc", "blastradius-app:v02",
        "qdisc", "add", "dev", "eth0", "root", "netem", "loss", "10%",
    ]  # fmt: skip
    await tc.delete_root_qdisc("redis")
    assert calls[-1][-5:] == ["qdisc", "del", "dev", "eth0", "root"]
    assert "NET_ADMIN" in calls[-1]
    await tc.qdiscs("redis")
    assert "NET_ADMIN" not in calls[-1] and calls[-1][-2:] == ["qdisc", "show"]
    await tc.host_qdiscs()
    assert calls[-1][:5] == ["docker", "run", "--rm", "--network", "host"]
    assert "NET_ADMIN" not in calls[-1]
    assert not any("sudo" in c or "nsenter" in c for argv in calls for c in argv)


async def test_qdisc_check_fails_on_netem_left() -> None:
    calls: list = []

    def tc_with(container_out: str, status: str = "running") -> SidecarTc:
        async def run(argv):
            calls.append(argv)
            if argv[4] == "host":
                return CommandResult(0, "qdisc fq_codel 0: dev ens3 root\n", "")
            return CommandResult(0, container_out, "")

        return SidecarTc(SidecarContainers(status), runner=run)

    out = await qdisc_check(tc_with("qdisc noqueue 0: dev eth0 root\n"))
    assert out["clean"] and not out["netem_left"]
    out = await qdisc_check(tc_with("qdisc netem 8001: dev eth0 root loss 10%\n"))
    assert out["netem_left"] and not out["clean"]
    out = await qdisc_check(tc_with("", status="exited"))
    assert not out["clean"] and "redis is not running" in out["errors"][0]


async def test_sidecar_failure_is_reported() -> None:
    async def run(argv):
        return CommandResult(125, "", "Unable to find image")

    with pytest.raises(NetnsError, match="Unable to find image"):
        await SidecarTc(SidecarContainers(), runner=run).qdiscs("redis")


def test_file_store_installs_every_variant(tmp_path) -> None:
    store = FileStore(ROOT / "deploy" / "v02", tmp_path)
    for kind, name in SOURCE_FILES:
        store.install(kind, name)
        assert (
            store.runtime_file(kind).read_bytes()
            == (ROOT / "deploy" / "v02" / SOURCE_FILES[(kind, name)]).read_bytes()
        )
    assert store.sha256("gateway", "bad") != store.sha256("gateway", "normal")


async def test_toxics_and_admin_urls() -> None:
    seen: list = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.content))
        if request.method == "GET" and request.url.path.endswith("/toxics"):
            return httpx.Response(200, json=[{"name": "v02_latency"}])
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tox = ToxiproxyToxics(client)
    await tox.add("checker_retriever", "v02_latency", "latency", {"latency": 50, "jitter": 0})
    _, url, body = seen[-1]
    assert url == "http://127.0.0.1:8474/proxies/checker_retriever/toxics"
    assert json.loads(body)["attributes"] == {"latency": 50, "jitter": 0}
    assert await tox.names("checker_retriever") == ["v02_latency"]
    admin = HttpAdmin(client)
    await admin.post("worker", "/admin/ballast", {"fraction": 0.95, "ramp_s": 30})
    assert seen[-1][1] == "http://127.0.0.1:19005/admin/ballast"
    await admin.get("retriever", "/admin/config")
    assert seen[-1][1] == "http://127.0.0.1:19004/admin/config"


async def test_compose_restart_argv() -> None:
    calls: list = []
    run = runner_for({}, calls)
    await ComposeControl(runner=run).restart("worker", 10)
    assert calls[-1][-4:] == ["restart", "-t", "10", "worker"]


# --- v0.2 reset ---------------------------------------------------------


def _reset_ctx():
    ctx = make_ctx()
    for s in ("toxiproxy", "jaeger", "prometheus", "loadgen"):
        ctx.containers.states[s] = ContainerState("running", None, None)
    return ctx


async def test_reset_restores_every_service() -> None:
    from blastradius.v02.reset import reset

    ctx = _reset_ctx()
    ctx.containers.states["retriever"] = ContainerState("exited", 137, None)
    ctx.admin.llm = {"mode": "error", "status": 503, "rate": 0.5}
    ctx.admin.checker = {"mode": "error"}
    ctx.admin.ballast = {"mode": "ballast", "fraction": 0.95}
    ctx.files.install("gateway", "bad")
    await ctx.admin.post("gateway", "/admin/reload")
    tox = FakeToxiproxyApi()
    info = await reset(ctx, tox, no_sleep, lambda: 0.0, probe_proxies=None)
    assert info["started"] == ["retriever"]
    assert ctx.admin.llm == {"mode": "none"} and ctx.admin.checker == {"mode": "none"}
    assert ctx.admin.ballast["mode"] == "none"
    assert ctx.admin.loaded == {"gateway": "normal", "checker": "normal", "retriever": "normal"}
    assert ("exec", "redis", "redis-cli") in ctx.containers.calls
    assert tox.cleared == 1


async def test_reset_refuses_a_leftover_netem_qdisc() -> None:
    from blastradius.experiment.reset import ResetError
    from blastradius.v02.reset import reset

    ctx = _reset_ctx()
    await ctx.netns.add_netem_loss("redis", 10.0)
    with pytest.raises(ResetError, match="netem"):
        await reset(ctx, FakeToxiproxyApi(), no_sleep, lambda: 0.0)
