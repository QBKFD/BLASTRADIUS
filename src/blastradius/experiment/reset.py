"""Reset before every run (PLAN.md experiment protocol, step 1): all containers
running and healthy, mock_llm and checker admin state reset, no stress-ng left
in the checker, Redis flushed, Toxiproxy toxics cleared and proxies enabled."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx

from blastradius.injector.interfaces import InjectorContext

SERVICES = (
    "redis",
    "toxiproxy",
    "jaeger",
    "prometheus",
    "checker",
    "mock_llm",
    "gateway",
    "loadgen",
)
HEALTHCHECKED = ("redis", "checker", "mock_llm", "gateway")
TOXIPROXY_API = "http://127.0.0.1:8474"
PROXY_WAIT_S = 120.0  # D-164


class ResetError(RuntimeError):
    pass


class ToxiproxyApi:
    def __init__(self, client: httpx.AsyncClient, base_url: str = TOXIPROXY_API) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def proxies(self) -> dict:
        resp = await self.client.get(self.base_url + "/proxies")
        resp.raise_for_status()
        return resp.json()

    async def clear(self) -> dict:
        """Remove every toxic and enable every proxy. Returns what was changed."""
        removed, enabled = [], []
        for name, proxy in (await self.proxies()).items():
            for toxic in proxy.get("toxics", []) or []:
                resp = await self.client.delete(
                    f"{self.base_url}/proxies/{name}/toxics/{toxic['name']}"
                )
                resp.raise_for_status()
                removed.append(f"{name}/{toxic['name']}")
            if not proxy.get("enabled", True):
                resp = await self.client.post(
                    f"{self.base_url}/proxies/{name}", json={"enabled": True}
                )
                resp.raise_for_status()
                enabled.append(name)
        left = [
            n
            for n, p in (await self.proxies()).items()
            if p.get("toxics") or not p.get("enabled", True)
        ]
        if left:
            raise ResetError(f"toxiproxy not clean: {left}")
        return {"toxics_removed": removed, "proxies_enabled": enabled}


async def reset(
    ctx: InjectorContext,
    toxiproxy: ToxiproxyApi,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    timeout_s: float = 90.0,
    restart_jaeger: Callable[[], Awaitable[None]] | None = None,
    probe_proxies: Callable[[], Awaitable[dict[str, bool]]] | None = None,
    proxy_wait_s: float = PROXY_WAIT_S,
) -> dict:
    """`restart_jaeger` empties Jaeger's in-memory store before the run (D-115):
    with max_traces 50,000 the store outgrows its 768m limit across runs."""
    jaeger_restarted = False
    if restart_jaeger is not None:
        await restart_jaeger()
        jaeger_restarted = True
    started = []
    for service in SERVICES:
        if (await ctx.containers.state(service)).status != "running":
            await ctx.containers.start(service)
            started.append(service)

    deadline = monotonic() + timeout_s
    while True:
        states = {s: await ctx.containers.state(s) for s in SERVICES}
        not_ready = [
            s
            for s, st in states.items()
            if st.status != "running" or (s in HEALTHCHECKED and st.healthy is not True)
        ]
        if not not_ready:
            break
        if monotonic() >= deadline:
            raise ResetError(f"not running or not healthy: {not_ready}")
        await sleep(1.0)

    await ctx.admin.llm_reset()
    if (await ctx.admin.llm_get_fault()).get("mode") != "none":
        raise ResetError("mock_llm fault mode not reset")

    # Exit code 1 means no process matched, which is the normal case.
    if await ctx.containers.exec("checker", ["pkill", "stress-ng"]) not in (0, 1):
        raise ResetError("pkill stress-ng failed in checker")

    ctx.policies.install("normal")
    await ctx.admin.checker_reload()
    if (await ctx.admin.checker_config()).get("policy_sha256") != ctx.policies.sha256("normal"):
        raise ResetError("checker policy not the normal policy")

    if await ctx.containers.exec("redis", ["redis-cli", "FLUSHALL"]) != 0:
        raise ResetError("redis FLUSHALL failed")

    tox = await toxiproxy.clear()

    # D-164: every proxy must answer a test connection within 1 s before load
    # starts (a Toxiproxy stall from the previous run must not leak into this one).
    proxies_ok_after_s = None
    if probe_proxies is not None:
        t0 = monotonic()
        deadline = t0 + proxy_wait_s
        while True:
            answers = await probe_proxies()
            bad = sorted(name for name, ok in answers.items() if not ok)
            if answers and not bad:
                proxies_ok_after_s = round(monotonic() - t0, 3)
                break
            if monotonic() >= deadline:
                raise ResetError(
                    f"toxiproxy proxies not answering after {proxy_wait_s:.0f} s: {bad}"
                )
            await sleep(1.0)
    return {
        "jaeger_restarted": jaeger_restarted,
        "started": started,
        **tox,
        "proxies_answered_after_s": proxies_ok_after_s,
    }
