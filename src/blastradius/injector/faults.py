"""The fault catalog (FAULTS.md) as code. Each fault: inject, verify, revert,
verify_reverted. Verification uses only the injector's own checks, never observed
symptoms."""

from __future__ import annotations

from dataclasses import dataclass, field

from blastradius.injector.interfaces import InjectorContext

STRESS_EXTRA_S = 30  # stress-ng timeout = fault duration + this; revert kills it earlier


@dataclass
class Fault:
    fault_id: str
    fault_name: str
    difficulty: str
    component: str
    fault_type: str
    params: dict = field(default_factory=dict)

    async def inject(self, ctx: InjectorContext) -> None:
        raise NotImplementedError

    async def verify(self, ctx: InjectorContext) -> bool:
        raise NotImplementedError

    async def revert(self, ctx: InjectorContext) -> None:
        raise NotImplementedError

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        raise NotImplementedError


class Control(Fault):
    """No injection. Placebo incident time only."""

    def __init__(self) -> None:
        super().__init__("none", "none", "none", "none", "none")

    async def inject(self, ctx: InjectorContext) -> None:
        return None

    async def verify(self, ctx: InjectorContext) -> bool:
        return True

    async def revert(self, ctx: InjectorContext) -> None:
        return None

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        return True


class _LlmModeFault(Fault):
    async def inject(self, ctx: InjectorContext) -> None:
        await ctx.admin.llm_set_fault(self.params)

    async def verify(self, ctx: InjectorContext) -> bool:
        current = await ctx.admin.llm_get_fault()
        return all(current.get(k) == v for k, v in self.params.items())

    async def revert(self, ctx: InjectorContext) -> None:
        await ctx.admin.llm_reset()

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        return (await ctx.admin.llm_get_fault()).get("mode") == "none"


class LlmOutage503(_LlmModeFault):
    def __init__(self) -> None:
        super().__init__(
            "F1",
            "llm_outage_503",
            "easy",
            "mock_llm",
            "error_responses",
            {"mode": "error", "status": 503, "rate": 1.0},
        )


class LlmRateLimit429(_LlmModeFault):
    def __init__(self, rps: float, retry_after_s: int = 1) -> None:
        super().__init__(
            "F3",
            "llm_rate_limit_429",
            "propagating",
            "mock_llm",
            "rate_limited",
            {"mode": "rate_limit", "rps": float(rps), "retry_after_s": retry_after_s},
        )


class RedisDown(Fault):
    def __init__(self) -> None:
        super().__init__("F2", "redis_down", "easy", "redis", "unavailable")

    async def inject(self, ctx: InjectorContext) -> None:
        await ctx.containers.stop("redis")

    async def verify(self, ctx: InjectorContext) -> bool:
        state = await ctx.containers.state("redis")
        return state.status == "exited" and not await ctx.redis.ping()

    async def revert(self, ctx: InjectorContext) -> None:
        await ctx.containers.start("redis")

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        return await ctx.redis.ping() and await ctx.admin.healthy("gateway")


class CheckerCpuPressure(Fault):
    def __init__(self, duration_s: int = 120, workers: int = 2) -> None:
        super().__init__(
            "F4",
            "checker_cpu_pressure",
            "propagating",
            "checker",
            "cpu_saturation",
            {"workers": workers, "timeout_s": duration_s + STRESS_EXTRA_S},
        )

    async def inject(self, ctx: InjectorContext) -> None:
        # --temp-path: the container runs as a non-root user whose working
        # directory (/app) is not writable; without it stress-ng aborts at once
        # ("temp-path '.' must be readable and writeable"), D-118.
        argv = [
            "stress-ng",
            "--cpu",
            str(self.params["workers"]),
            "--timeout",
            f"{self.params['timeout_s']}s",
            "--temp-path",
            "/tmp",
        ]
        await ctx.containers.exec_detached("checker", argv)

    async def _running(self, ctx: InjectorContext) -> bool:
        return any("stress-ng" in line for line in await ctx.containers.top("checker"))

    async def verify(self, ctx: InjectorContext) -> bool:
        return await self._running(ctx)

    async def revert(self, ctx: InjectorContext) -> None:
        await ctx.containers.exec("checker", ["pkill", "stress-ng"])

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        return not await self._running(ctx)


class CheckerCrash(Fault):
    def __init__(self) -> None:
        super().__init__("F5", "checker_crash", "silent/misleading", "checker", "unavailable")

    async def inject(self, ctx: InjectorContext) -> None:
        await ctx.containers.kill("checker", "KILL")

    async def verify(self, ctx: InjectorContext) -> bool:
        state = await ctx.containers.state("checker")
        return state.status == "exited" and state.exit_code == 137

    async def revert(self, ctx: InjectorContext) -> None:
        await ctx.containers.start("checker")

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        state = await ctx.containers.state("checker")
        return state.status == "running" and state.healthy is True


class CheckerBadConfig(Fault):
    def __init__(self) -> None:
        super().__init__(
            "F6",
            "checker_bad_config",
            "silent/misleading",
            "checker",
            "misconfiguration",
            {"policy": "block_all"},
        )

    async def _install(self, ctx: InjectorContext, name: str) -> None:
        ctx.policies.install(name)
        await ctx.admin.checker_reload()

    async def _loaded(self, ctx: InjectorContext, name: str) -> bool:
        config = await ctx.admin.checker_config()
        return config.get("policy_sha256") == ctx.policies.sha256(name)

    async def inject(self, ctx: InjectorContext) -> None:
        await self._install(ctx, "block_all")

    async def verify(self, ctx: InjectorContext) -> bool:
        return await self._loaded(ctx, "block_all")

    async def revert(self, ctx: InjectorContext) -> None:
        await self._install(ctx, "normal")

    async def verify_reverted(self, ctx: InjectorContext) -> bool:
        return await self._loaded(ctx, "normal")


def catalog(f3_rps: float, duration_s: int = 120) -> dict[str, Fault]:
    """F1 to F6 plus the control. F3's rate is set after the capacity test."""
    faults: list[Fault] = [
        LlmOutage503(),
        RedisDown(),
        LlmRateLimit429(rps=f3_rps),
        CheckerCpuPressure(duration_s=duration_s),
        CheckerCrash(),
        CheckerBadConfig(),
        Control(),
    ]
    return {f.fault_id: f for f in faults}
