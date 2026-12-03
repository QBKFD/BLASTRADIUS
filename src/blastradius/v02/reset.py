"""Reset before every v0.2 run (PLAN.md protocol step 1, extended for v0.2):
all containers running and healthy, every admin fault mode off, normal config
files loaded, no stress-ng in the retriever, no ballast in the worker, Redis
flushed, no netem qdisc in the redis namespace, Toxiproxy clean and every proxy
answering (D-164)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from blastradius.experiment.reset import PROXY_WAIT_S, ResetError, ToxiproxyApi
from blastradius.v02.faults import V02Context

SERVICES = (
    "redis", "toxiproxy", "jaeger", "prometheus", "retriever", "checker", "mock_llm",
    "worker", "gateway", "loadgen",
)  # fmt: skip
HEALTHCHECKED = ("redis", "retriever", "checker", "mock_llm", "worker", "gateway")
CONFIG_KEYS = {
    "checker": "policy_sha256",
    "retriever": "index_sha256",
    "gateway": "config_sha256",
}


async def reset(
    ctx: V02Context,
    toxiproxy: ToxiproxyApi,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    timeout_s: float = 90.0,
    restart_jaeger: Callable[[], Awaitable[None]] | None = None,
    probe_proxies: Callable[[], Awaitable[dict[str, bool]]] | None = None,
    proxy_wait_s: float = PROXY_WAIT_S,
) -> dict:
    if restart_jaeger is not None:
        await restart_jaeger()
    started = []
    for s in SERVICES:
        if (await ctx.containers.state(s)).status != "running":
            await ctx.containers.start(s)
            started.append(s)

    deadline = monotonic() + timeout_s
    while True:
        states = {s: await ctx.containers.state(s) for s in SERVICES}
        not_ready = [
            s for s, st in states.items()
            if st.status != "running" or (s in HEALTHCHECKED and st.healthy is not True)
        ]  # fmt: skip
        if not not_ready:
            break
        if monotonic() >= deadline:
            raise ResetError(f"not running or not healthy: {not_ready}")
        await sleep(1.0)

    for service in ("mock_llm", "checker"):
        await ctx.admin.post(service, "/admin/reset")
        if (await ctx.admin.get(service, "/admin/fault")).get("mode") != "none":
            raise ResetError(f"{service} fault mode not reset")
    await ctx.admin.post("worker", "/admin/reset")
    if (await ctx.admin.get("worker", "/admin/ballast")).get("mode") != "none":
        raise ResetError("worker ballast not released")

    if await ctx.containers.exec("retriever", ["pkill", "stress-ng"]) not in (0, 1):
        raise ResetError("pkill stress-ng failed in retriever")

    for kind, key in CONFIG_KEYS.items():
        ctx.files.install(kind, "normal")
        await ctx.admin.post(kind, "/admin/reload")
        if (await ctx.admin.get(kind, "/admin/config")).get(key) != ctx.files.sha256(
            kind, "normal"
        ):
            raise ResetError(f"{kind} config not the normal one")

    if await ctx.containers.exec("redis", ["redis-cli", "FLUSHALL"]) != 0:
        raise ResetError("redis FLUSHALL failed")

    # A netem qdisc left behind would change the next run; it is never removed
    # silently here (the post-run check stops the batch first, D-175).
    if "netem" in await ctx.netns.qdiscs("redis"):
        raise ResetError("netem qdisc present in the redis network namespace")

    tox = await toxiproxy.clear()

    proxies_ok_after_s = None
    if probe_proxies is not None:
        t0 = monotonic()
        deadline = t0 + proxy_wait_s
        while True:
            answers = await probe_proxies()
            bad = sorted(n for n, ok in answers.items() if not ok)
            if answers and not bad:
                proxies_ok_after_s = round(monotonic() - t0, 3)
                break
            if monotonic() >= deadline:
                raise ResetError(
                    f"toxiproxy proxies not answering after {proxy_wait_s:.0f} s: {bad}"
                )
            await sleep(1.0)
    return {
        "jaeger_restarted": restart_jaeger is not None,
        "started": started,
        **tox,
        "proxies_answered_after_s": proxies_ok_after_s,
    }
