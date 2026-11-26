from __future__ import annotations

import asyncio
import math
from pathlib import Path

import pytest

from blastradius.loadgen import prompts
from blastradius.loadgen.runner import (
    OVERFLOW,
    percentile,
    read_records,
    run_schedule,
    summarise,
    write_records,
)
from blastradius.loadgen.schedule import N_CLIENTS, build_schedule

PROMPTS = prompts.generate(n=200, n_malicious=10)


def test_same_seed_same_schedule() -> None:
    a = build_schedule(7, 20, 60, PROMPTS)
    assert a == build_schedule(7, 20, 60, PROMPTS)
    assert a != build_schedule(8, 20, 60, PROMPTS)


def test_schedule_properties() -> None:
    s = build_schedule(1, 20, 600, PROMPTS)
    expected = 20 * 600
    assert abs(len(s) - expected) < 5 * math.sqrt(expected)
    offsets = [r.offset_s for r in s]
    assert offsets == sorted(offsets) and offsets[-1] < 600
    assert len({r.request_id for r in s}) == len(s)
    assert {r.client_id for r in s} <= {f"client-{i:02d}" for i in range(N_CLIENTS)}
    assert len({r.client_id for r in s}) == N_CLIENTS
    malicious = sum(r.prompt_label == "malicious" for r in s) / len(s)
    assert 0.03 < malicious < 0.07


def test_schedule_rejects_bad_rate() -> None:
    with pytest.raises(ValueError):
        build_schedule(1, 0, 10, PROMPTS)


async def test_open_loop_does_not_wait_for_responses() -> None:
    schedule = build_schedule(3, 100, 0.3, PROMPTS)
    assert len(schedule) > 10
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    start = loop.time()
    send_times: list[float] = []

    async def slow_send(req) -> int:
        send_times.append(loop.time() - start)
        await release.wait()  # no response until every request has been sent
        return 200

    async def release_later() -> None:
        await asyncio.sleep(0.6)
        release.set()

    releaser = asyncio.create_task(release_later())
    records = await run_schedule(schedule, slow_send)
    await releaser
    assert len(send_times) == len(schedule)
    assert max(send_times) < 0.45
    for planned, sent in zip(schedule, sorted(send_times), strict=True):
        assert abs(sent - planned.offset_s) < 0.05
    assert all(r.status == "200" for r in records)
    assert all(r.latency_ms is not None and r.latency_ms > 100 for r in records)


async def test_in_flight_cap_overflow_counted() -> None:
    schedule = build_schedule(5, 200, 0.1, PROMPTS)
    release = asyncio.Event()

    async def blocked_send(req) -> int:
        await release.wait()
        return 200

    async def release_later() -> None:
        await asyncio.sleep(0.3)
        release.set()

    releaser = asyncio.create_task(release_later())
    records = await run_schedule(schedule, blocked_send, in_flight_cap=3)
    await releaser
    statuses = [r.status for r in records]
    assert statuses.count("200") == 3
    assert statuses.count(OVERFLOW) == len(schedule) - 3
    assert all(r.sent_ts is None for r in records if r.status == OVERFLOW)


async def test_error_status_strings_and_roundtrip(tmp_path: Path) -> None:
    schedule = build_schedule(9, 200, 0.05, PROMPTS)
    results = iter(["timeout", 503, "error:ConnectError"] * 100)

    async def send(req):
        return next(results)

    records = await run_schedule(schedule, send)
    for name in ("r.csv", "r.csv.gz"):
        path = tmp_path / name
        write_records(records, path)
        assert read_records(path) == records
    summary = summarise(records)
    assert summary["requests"] == len(schedule)
    assert set(summary["status_counts"]) <= {"timeout", "503", "error:ConnectError"}
    assert summary["lag_ms_p99"] is not None


def test_percentile_nearest_rank() -> None:
    assert percentile([], 50) is None
    assert percentile([5.0], 99) == 5.0
    values = [float(i) for i in range(1, 101)]
    assert percentile(values, 50) == 50.0
    assert percentile(values, 99) == 99.0
    assert percentile(values, 100) == 100.0
