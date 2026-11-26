"""Load generator CLI.

python -m blastradius.loadgen run --target URL --rate R --duration S --seed N --out F
python -m blastradius.loadgen idle   # keeps the container up; runs are started by exec
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
from pathlib import Path

from blastradius.loadgen import prompts as prompt_set
from blastradius.loadgen.runner import (
    IN_FLIGHT_CAP,
    http_sender,
    make_client,
    run_schedule,
    summarise,
    write_records,
)
from blastradius.loadgen.schedule import build_schedule


async def _run(args: argparse.Namespace) -> dict:
    schedule = build_schedule(args.seed, args.rate, args.duration, prompt_set.load(args.prompts))
    async with make_client(args.in_flight_cap) as client:
        records = await run_schedule(
            schedule, http_sender(client, args.target), in_flight_cap=args.in_flight_cap
        )
    write_records(records, args.out)
    return summarise(records)


async def _idle() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.loadgen")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="send one open-loop schedule")
    run.add_argument("--target", default="http://toxiproxy:18080/v1/chat")
    run.add_argument("--rate", type=float, required=True, help="requests per second")
    run.add_argument("--duration", type=float, required=True, help="seconds")
    run.add_argument("--seed", type=int, required=True)
    run.add_argument("--prompts", type=Path, default=Path("data/prompts.jsonl"))
    run.add_argument("--in-flight-cap", type=int, default=IN_FLIGHT_CAP)
    run.add_argument("--out", type=Path, required=True)
    sub.add_parser("idle", help="wait for SIGTERM")
    args = parser.parse_args()
    if args.cmd == "idle":
        asyncio.run(_idle())
        return
    print(json.dumps(asyncio.run(_run(args)), indent=2))


if __name__ == "__main__":
    main()
