"""Run one fault: inject, confirm, hold, revert, confirm; return ground truth."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

from blastradius.injector.faults import Fault
from blastradius.injector.ground_truth import GroundTruth, utc_iso
from blastradius.injector.interfaces import InjectorContext

Sleep = Callable[[float], Awaitable[None]]


class RevertError(RuntimeError):
    """The revert could not be confirmed. The system is not in a clean state."""

    def __init__(self, record: GroundTruth) -> None:
        super().__init__(f"revert not confirmed for {record.fault_id} in {record.run_id}")
        self.record = record


async def poll(
    check: Callable[[], Awaitable[bool]],
    timeout_s: float,
    interval_s: float,
    sleep: Sleep,
    clock: Callable[[], float],
) -> bool:
    deadline = clock() + timeout_s
    while True:
        if await check():
            return True
        if clock() >= deadline:
            return False
        await sleep(interval_s)


async def execute(
    fault: Fault,
    ctx: InjectorContext,
    run_id: str,
    duration_s: float,
    git_sha: str,
    now: Callable[[], float] = time.time,
    sleep: Sleep = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    verify_timeout_s: float = 10.0,
    revert_timeout_s: float = 60.0,
    poll_interval_s: float = 0.1,
) -> GroundTruth:
    """The fault is held for `duration_s` after injection is confirmed (or after the
    verify timeout, if it never is). Raises RevertError if the revert is not
    confirmed; the record is attached."""
    record = GroundTruth(
        run_id=run_id,
        fault_id=fault.fault_id,
        fault_name=fault.fault_name,
        difficulty=fault.difficulty,
        component=fault.component,
        fault_type=fault.fault_type,
        params=dict(fault.params),
        injector_git_sha=git_sha,
    )
    record.inject_issued_at = utc_iso(now())
    try:
        await fault.inject(ctx)
        record.injection_verified = await poll(
            lambda: fault.verify(ctx), verify_timeout_s, poll_interval_s, sleep, monotonic
        )
    except Exception:
        # Inject or verify failed with an error, not a False: revert at once
        # (best effort) so the fault does not stay in, then let the error stop the
        # runner.
        with contextlib.suppress(Exception):
            await fault.revert(ctx)
        raise
    if record.injection_verified:
        record.inject_confirmed_at = utc_iso(now())
        # v0.2: facts known only after injection (G12's on-periods) go into params.
        observed = getattr(fault, "observed", None)
        if observed is not None:
            record.params.update(await observed(ctx))

    await sleep(duration_s)

    record.revert_issued_at = utc_iso(now())
    await fault.revert(ctx)
    reverted = await poll(
        lambda: fault.verify_reverted(ctx), revert_timeout_s, poll_interval_s, sleep, monotonic
    )
    if not reverted:
        raise RevertError(record)
    record.revert_confirmed_at = utc_iso(now())
    return record
