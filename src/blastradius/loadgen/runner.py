"""Send a schedule open loop and record one line per request (D-075).

Each request is sent at its planned time whether or not earlier ones returned. A
request that would exceed the in-flight cap is not sent and is logged as
"overflow".
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import io
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import httpx

from blastradius.common import REQUEST_ID_HEADER
from blastradius.loadgen.schedule import PlannedRequest

IN_FLIGHT_CAP = 500
CLIENT_TIMEOUT_S = 15.0
OVERFLOW = "overflow"
TIMEOUT = "timeout"

Sender = Callable[[PlannedRequest], Awaitable[int | str]]


@dataclass
class RequestRecord:
    request_id: str
    planned_ts: float  # unix seconds
    sent_ts: float | None
    latency_ms: float | None
    status: str  # HTTP status, "timeout", "error:<type>" or "overflow"
    client_id: str
    prompt_id: str
    prompt_label: str


async def run_schedule(
    schedule: list[PlannedRequest],
    send: Sender,
    in_flight_cap: int = IN_FLIGHT_CAP,
    wall_clock: Callable[[], float] = time.time,
) -> list[RequestRecord]:
    loop = asyncio.get_running_loop()
    start_mono = loop.time()
    start_wall = wall_clock()
    records: list[RequestRecord] = []
    tasks: set[asyncio.Task] = set()
    in_flight = 0

    def record(req: PlannedRequest, sent: float | None, latency: float | None, status: str):
        records.append(
            RequestRecord(
                request_id=req.request_id,
                planned_ts=start_wall + req.offset_s,
                sent_ts=None if sent is None else start_wall + (sent - start_mono),
                latency_ms=latency,
                status=status,
                client_id=req.client_id,
                prompt_id=req.prompt_id,
                prompt_label=req.prompt_label,
            )
        )

    async def one(req: PlannedRequest, sent: float) -> None:
        nonlocal in_flight
        try:
            status = await send(req)
        finally:
            in_flight -= 1
        record(req, sent, (loop.time() - sent) * 1000.0, str(status))

    for req in schedule:
        delay = start_mono + req.offset_s - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        if in_flight >= in_flight_cap:
            record(req, None, None, OVERFLOW)
            continue
        in_flight += 1
        task = asyncio.create_task(one(req, loop.time()))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    if tasks:
        await asyncio.gather(*tasks)
    records.sort(key=lambda r: r.planned_ts)
    return records


def http_sender(client: httpx.AsyncClient, url: str) -> Sender:
    async def send(req: PlannedRequest) -> int | str:
        try:
            resp = await client.post(
                url,
                json={"client_id": req.client_id, "prompt": req.prompt},
                headers={REQUEST_ID_HEADER: req.request_id},
            )
        except httpx.TimeoutException:
            return TIMEOUT
        except httpx.HTTPError as exc:
            return f"error:{type(exc).__name__}"
        return resp.status_code

    return send


def make_client(in_flight_cap: int = IN_FLIGHT_CAP) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=in_flight_cap, max_keepalive_connections=100)
    return httpx.AsyncClient(timeout=CLIENT_TIMEOUT_S, limits=limits)


COLUMNS = [f.name for f in fields(RequestRecord)]


def write_records(records: list[RequestRecord], path: Path) -> None:
    """CSV, gzip-compressed if the name ends in .gz."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS)
    writer.writeheader()
    for r in records:
        writer.writerow({k: ("" if v is None else v) for k, v in asdict(r).items()})
    data = buf.getvalue().encode()
    path.write_bytes(gzip.compress(data, mtime=0) if path.suffix == ".gz" else data)


def read_records(path: Path) -> list[RequestRecord]:
    raw = path.read_bytes()
    text = (gzip.decompress(raw) if path.suffix == ".gz" else raw).decode()

    def opt(v: str) -> float | None:
        return None if v == "" else float(v)

    return [
        RequestRecord(
            request_id=row["request_id"],
            planned_ts=float(row["planned_ts"]),
            sent_ts=opt(row["sent_ts"]),
            latency_ms=opt(row["latency_ms"]),
            status=row["status"],
            client_id=row["client_id"],
            prompt_id=row["prompt_id"],
            prompt_label=row["prompt_label"],
        )
        for row in csv.DictReader(io.StringIO(text))
    ]


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile, q in [0, 100]."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), int(-(-q * len(ordered) // 100))))
    return ordered[rank - 1]


def summarise(records: list[RequestRecord]) -> dict:
    lags = [(r.sent_ts - r.planned_ts) * 1000.0 for r in records if r.sent_ts is not None]
    latencies = [r.latency_ms for r in records if r.latency_ms is not None]
    return {
        "requests": len(records),
        "status_counts": dict(sorted(Counter(r.status for r in records).items())),
        "lag_ms_p50": percentile(lags, 50),
        "lag_ms_p99": percentile(lags, 99),
        "lag_ms_max": max(lags) if lags else None,
        "latency_ms_p50": percentile(latencies, 50),
        "latency_ms_p95": percentile(latencies, 95),
        "latency_ms_p99": percentile(latencies, 99),
    }
