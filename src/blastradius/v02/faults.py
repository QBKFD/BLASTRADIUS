"""v0.2 fault catalog (V02_DESIGN.md "Fault catalog", D-175, D-176) as code.

15 fault conditions G01 to G15 and 3 control types C1 to C3. As in v0.1, each
fault has inject, verify, revert and verify_reverted, and verification uses only
the injector's own checks, never observed symptoms. Controls keep fault_id
"none" (the scorer's control marker); their type is in fault_name and in
params["decoy"].
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from blastradius.injector.faults import STRESS_EXTRA_S, Fault
from blastradius.injector.interfaces import ContainerControl, RedisProbe
from blastradius.v02 import topology

ALL_IDS = (*(f"G{i:02d}" for i in range(1, 16)), "C1", "C2", "C3")
# The 13 conditions in the dev and test schedules (D-177, G07 back by D-179). The
# others stay defined for debug and headroom runs.
SCHEDULE_IDS = (
    "G01", "G03", "G06", "G07", "G09", "G10", "G11", "G12", "G14", "G15", "C1", "C2", "C3",
)  # fmt: skip


class AdminApi(Protocol):
    async def get(self, service: str, path: str) -> dict: ...

    async def post(self, service: str, path: str, body: dict | None = None) -> dict: ...

    async def healthy(self, service: str) -> bool: ...


class ConfigFiles(Protocol):
    """Runtime config files the containers read: kind is gateway, checker or
    retriever; name is normal or the fault variant."""

    def install(self, kind: str, name: str) -> None: ...

    def sha256(self, kind: str, name: str) -> str: ...


class Toxics(Protocol):
    async def add(self, proxy: str, name: str, toxic_type: str, attributes: dict) -> None: ...

    async def remove(self, proxy: str, name: str) -> None: ...

    async def names(self, proxy: str) -> list[str]: ...


class Netns(Protocol):
    async def add_netem_loss(self, service: str, loss_pct: float) -> None: ...

    async def delete_root_qdisc(self, service: str) -> None: ...

    async def qdiscs(self, service: str) -> str: ...


@dataclass
class V02Context:
    containers: ContainerControl
    admin: AdminApi
    files: ConfigFiles
    toxics: Toxics
    netns: Netns
    redis: RedisProbe


@dataclass
class V02Fault(Fault):
    load_spike: dict | None = field(default=None, kw_only=True)

    async def observed(self, ctx: V02Context) -> dict:
        """Facts known only after injection (G12's on-periods); added to params."""
        return {}


# --- mock_llm modes ---------------------------------------------------------


class LlmMode(V02Fault):
    async def inject(self, ctx: V02Context) -> None:
        await ctx.admin.post("mock_llm", "/admin/fault", self.params)

    async def verify(self, ctx: V02Context) -> bool:
        current = await ctx.admin.get("mock_llm", "/admin/fault")
        return all(current.get(k) == v for k, v in self.params.items())

    async def revert(self, ctx: V02Context) -> None:
        await ctx.admin.post("mock_llm", "/admin/reset")

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return (await ctx.admin.get("mock_llm", "/admin/fault")).get("mode") == "none"


def llm_errors(fault_id: str, rate: float) -> LlmMode:
    pct = round(rate * 100)
    return LlmMode(
        fault_id, f"llm_partial_503_{pct}pct", f"graded {pct}%", "mock_llm", "error_responses",
        {"mode": "error", "status": 503, "rate": rate},
    )  # fmt: skip


def llm_rate_limit(rps: float) -> LlmMode:
    return LlmMode(
        "G04", "llm_rate_limit_429", "propagating", "mock_llm", "rate_limited",
        {"mode": "rate_limit", "rps": float(rps), "retry_after_s": 1},
    )  # fmt: skip


# --- Toxiproxy latency on every proxy in front of a component ---------------


class ProxyLatency(V02Fault):
    TOXIC = "v02_latency"

    def __init__(self, fault_id: str, latency_ms: int, callee: str = "retriever") -> None:
        super().__init__(
            fault_id, f"{callee}_latency_{latency_ms}ms", "deep", callee, "added_latency",
            {"latency_ms": latency_ms, "proxies": topology.proxies_to(callee)},
        )  # fmt: skip

    async def inject(self, ctx: V02Context) -> None:
        for proxy in self.params["proxies"]:
            await ctx.toxics.add(
                proxy, self.TOXIC, "latency", {"latency": self.params["latency_ms"], "jitter": 0}
            )

    async def _present(self, ctx: V02Context) -> list[bool]:
        return [self.TOXIC in await ctx.toxics.names(p) for p in self.params["proxies"]]

    async def verify(self, ctx: V02Context) -> bool:
        return all(await self._present(ctx))

    async def revert(self, ctx: V02Context) -> None:
        for proxy in self.params["proxies"]:
            if self.TOXIC in await ctx.toxics.names(proxy):
                await ctx.toxics.remove(proxy, self.TOXIC)

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return not any(await self._present(ctx))


# --- container faults -------------------------------------------------------


class CpuPressure(V02Fault):
    def __init__(self, fault_id: str, service: str, duration_s: int, workers: int = 2) -> None:
        super().__init__(
            fault_id, f"{service}_cpu_pressure", "deep", service, "cpu_saturation",
            {"workers": workers, "timeout_s": duration_s + STRESS_EXTRA_S},
        )  # fmt: skip

    async def inject(self, ctx: V02Context) -> None:
        argv = ["stress-ng", "--cpu", str(self.params["workers"]), "--timeout",
                f"{self.params['timeout_s']}s", "--temp-path", "/tmp"]  # fmt: skip
        await ctx.containers.exec_detached(self.component, argv)

    async def _running(self, ctx: V02Context) -> bool:
        return any("stress-ng" in ln for ln in await ctx.containers.top(self.component))

    async def verify(self, ctx: V02Context) -> bool:
        return await self._running(ctx)

    async def revert(self, ctx: V02Context) -> None:
        await ctx.containers.exec(self.component, ["pkill", "stress-ng"])

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return not await self._running(ctx)


class Crash(V02Fault):
    def __init__(self, fault_id: str, service: str) -> None:
        super().__init__(fault_id, f"{service}_crash", "deep", service, "unavailable")

    async def inject(self, ctx: V02Context) -> None:
        await ctx.containers.kill(self.component, "KILL")

    async def verify(self, ctx: V02Context) -> bool:
        st = await ctx.containers.state(self.component)
        return st.status == "exited" and st.exit_code == 137

    async def revert(self, ctx: V02Context) -> None:
        await ctx.containers.start(self.component)

    async def verify_reverted(self, ctx: V02Context) -> bool:
        st = await ctx.containers.state(self.component)
        return st.status == "running" and st.healthy is True


class RedisDown(V02Fault):
    def __init__(self) -> None:
        super().__init__("G10", "redis_down", "shared", "redis", "unavailable")

    async def inject(self, ctx: V02Context) -> None:
        await ctx.containers.stop("redis")

    async def verify(self, ctx: V02Context) -> bool:
        st = await ctx.containers.state("redis")
        return st.status == "exited" and not await ctx.redis.ping()

    async def revert(self, ctx: V02Context) -> None:
        await ctx.containers.start("redis")

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return await ctx.redis.ping() and await ctx.admin.healthy("gateway")


class RedisPacketLoss(V02Fault):
    """netem in the redis container's network namespace only, set from a sidecar
    container (D-175, D-177)."""

    def __init__(self, loss_pct: float = 10.0) -> None:
        super().__init__(
            "G11", "redis_packet_loss", "shared", "redis", "network_loss",
            {"loss_pct": loss_pct, "tool": "tc netem in a sidecar"},
        )  # fmt: skip

    async def inject(self, ctx: V02Context) -> None:
        await ctx.netns.add_netem_loss("redis", self.params["loss_pct"])

    async def verify(self, ctx: V02Context) -> bool:
        out = await ctx.netns.qdiscs("redis")
        return "netem" in out and f"loss {self.params['loss_pct']:g}%" in out

    async def revert(self, ctx: V02Context) -> None:
        if "netem" in await ctx.netns.qdiscs("redis"):
            await ctx.netns.delete_root_qdisc("redis")

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return "netem" not in await ctx.netns.qdiscs("redis")


# --- config file faults -----------------------------------------------------


class ConfigSwap(V02Fault):
    """Replace a service's runtime config file and reload it (G09, G15)."""

    async def _install(self, ctx: V02Context, name: str) -> None:
        ctx.files.install(self.component, name)
        await ctx.admin.post(self.component, "/admin/reload")

    async def _loaded(self, ctx: V02Context, name: str) -> bool:
        conf = await ctx.admin.get(self.component, "/admin/config")
        key = {"gateway": "config_sha256", "retriever": "index_sha256"}[self.component]
        return conf.get(key) == ctx.files.sha256(self.component, name)

    async def inject(self, ctx: V02Context) -> None:
        await self._install(ctx, self.params["variant"])

    async def verify(self, ctx: V02Context) -> bool:
        return await self._loaded(ctx, self.params["variant"])

    async def revert(self, ctx: V02Context) -> None:
        await self._install(ctx, "normal")

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return await self._loaded(ctx, "normal")


def retriever_empty_index() -> ConfigSwap:
    return ConfigSwap(
        "G09", "retriever_empty_index", "deep/silent", "retriever", "misconfiguration",
        {"variant": "empty"},
    )  # fmt: skip


def gateway_bad_timeout() -> ConfigSwap:
    return ConfigSwap(
        "G15", "gateway_checker_timeout_12ms", "entry/misleading", "gateway", "misconfiguration",
        {"variant": "bad", "checker_timeout_s": 0.012},
    )  # fmt: skip


# --- admin-mode faults ------------------------------------------------------


class CheckerIntermittentErrors(V02Fault):
    def __init__(self) -> None:
        super().__init__(
            "G12", "checker_intermittent_500", "intermittent", "checker", "error_responses",
            {"mode": "error", "status": 500, "rate": 0.5, "on_s": 10, "off_s": 20, "cycles": 4},
        )  # fmt: skip

    async def inject(self, ctx: V02Context) -> None:
        await ctx.admin.post("checker", "/admin/fault", self.params)

    async def verify(self, ctx: V02Context) -> bool:
        current = await ctx.admin.get("checker", "/admin/fault")
        return all(current.get(k) == v for k, v in self.params.items())

    async def observed(self, ctx: V02Context) -> dict:
        current = await ctx.admin.get("checker", "/admin/fault")
        return {"on_periods": current.get("on_periods", [])}

    async def revert(self, ctx: V02Context) -> None:
        await ctx.admin.post("checker", "/admin/reset")

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return (await ctx.admin.get("checker", "/admin/fault")).get("mode") == "none"


class WorkerMemoryPressure(V02Fault):
    def __init__(self, fraction: float = 0.95, ramp_s: float = 30.0) -> None:
        super().__init__(
            "G14", "worker_memory_pressure", "async", "worker", "memory_saturation",
            {"fraction": fraction, "ramp_s": ramp_s},
        )  # fmt: skip

    async def inject(self, ctx: V02Context) -> None:
        await ctx.admin.post("worker", "/admin/ballast", self.params)

    async def verify(self, ctx: V02Context) -> bool:
        current = await ctx.admin.get("worker", "/admin/ballast")
        return (
            current.get("mode") == "ballast" and current.get("fraction") == self.params["fraction"]
        )

    async def revert(self, ctx: V02Context) -> None:
        # The worker may have been OOM-killed; start it again, then release.
        st = await ctx.containers.state("worker")
        if st.status != "running":
            await ctx.containers.start("worker")
            return
        await ctx.admin.post("worker", "/admin/reset")

    async def verify_reverted(self, ctx: V02Context) -> bool:
        st = await ctx.containers.state("worker")
        if st.status != "running" or st.healthy is not True:
            return False
        return (await ctx.admin.get("worker", "/admin/ballast")).get("mode") == "none"


# --- controls ---------------------------------------------------------------


class PlainControl(V02Fault):
    def __init__(self, name: str = "control_plain", decoy: str = "plain", **params) -> None:
        super().__init__("none", name, "none", "none", "none", {"decoy": decoy, **params})

    async def inject(self, ctx: V02Context) -> None:
        return None

    async def verify(self, ctx: V02Context) -> bool:
        return True

    async def revert(self, ctx: V02Context) -> None:
        return None

    async def verify_reverted(self, ctx: V02Context) -> bool:
        return True


class RestartDecoy(PlainControl):
    """Graceful restart of the worker at the placebo time (D-175)."""

    def __init__(self, timeout_s: int = 10) -> None:
        super().__init__("control_restart", "restart", service="worker", stop_timeout_s=timeout_s)

    async def inject(self, ctx: V02Context) -> None:
        await ctx.containers.restart("worker", self.params["stop_timeout_s"])

    async def verify(self, ctx: V02Context) -> bool:
        st = await ctx.containers.state("worker")
        return st.status == "running"

    async def verify_reverted(self, ctx: V02Context) -> bool:
        st = await ctx.containers.state("worker")
        return st.status == "running" and st.healthy is True


class LoadSpikeDecoy(PlainControl):
    """Load x factor for duration_s from the placebo time. The spike is part of
    the load generator's schedule; the injector only records it."""

    def __init__(self, factor: float = 1.5, duration_s: float = 60.0) -> None:
        super().__init__("control_load_spike", "load_spike", factor=factor, duration_s=duration_s)
        self.load_spike = {"factor": factor, "duration_s": duration_s}


def catalog(g04_rps: float, duration_s: int = 120) -> dict[str, V02Fault]:
    """Every defined condition, keyed by id (G01 to G15, C1 to C3); the schedules
    use SCHEDULE_IDS (D-177, D-179). G04's rate is set after the capacity check, as F3's
    was (D-110)."""
    faults: dict[str, V02Fault] = {
        "G01": llm_errors("G01", 0.05),
        "G02": llm_errors("G02", 0.20),
        "G03": llm_errors("G03", 0.50),
        "G04": llm_rate_limit(g04_rps),
        "G05": ProxyLatency("G05", 50),
        "G06": ProxyLatency("G06", 500),
        "G07": CpuPressure("G07", "retriever", duration_s),
        "G08": Crash("G08", "retriever"),
        "G09": retriever_empty_index(),
        "G10": RedisDown(),
        "G11": RedisPacketLoss(10.0),
        "G12": CheckerIntermittentErrors(),
        "G13": Crash("G13", "worker"),
        "G14": WorkerMemoryPressure(),
        "G15": gateway_bad_timeout(),
        "C1": PlainControl(),
        "C2": RestartDecoy(),
        "C3": LoadSpikeDecoy(),
    }
    assert tuple(faults) == ALL_IDS
    return faults
