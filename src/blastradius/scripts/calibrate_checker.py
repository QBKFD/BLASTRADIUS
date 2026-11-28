"""Checker CPU work calibration (STAGE1.md step 10, rule in DECISIONS.md D-101).

Rule: for each candidate `cpu_iterations` value the checker is recreated with that
value, then 50 warm-up and 300 measured sequential POST /classify requests are sent
from the loadgen container straight to checker:8001. The measured value is the
server-side duration of the checker's `POST /classify` server span, read from
Jaeger. The candidate whose median is closest to 5 ms is chosen (tie: the smaller
value). The sweep stops without a choice if even the smallest candidate's median is
above 5 ms, or if the largest candidate's median is below 5 ms.

Host side (needs docker, Jaeger on 127.0.0.1:16686, checker admin on 19002):
  uv run python -m blastradius.scripts.calibrate_checker sweep --out DIR
Inside the loadgen container (called by `sweep`):
  python -m blastradius.scripts.calibrate_checker send --n 350
Inside the checker container (in-process CPU work only, for reference):
  python -m blastradius.scripts.calibrate_checker inprocess --iterations N
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from blastradius.checker.scoring import cpu_work

TARGET_MS = 5.0
CANDIDATES = (500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 5000, 6000, 8000)
WARMUP = 50
MEASURED = 300
COMPOSE = ["docker", "compose", "-f", "deploy/compose.yaml"]
CHECKER_ADMIN = "http://127.0.0.1:19002"
SPAN_EXPORT_WAIT_S = 4.0


def measure_ms(iterations: int, repeats: int = 200) -> float:
    """Median wall time of cpu_work in milliseconds (in-process, no server)."""
    times = []
    for i in range(repeats):
        start = time.perf_counter()
        cpu_work(f"calibration prompt {i}", iterations)
        times.append((time.perf_counter() - start) * 1000.0)
    return statistics.median(times)


def iterations_for_target(
    measure: Callable[[int], float], target_ms: float = TARGET_MS, start: int = 1000
) -> tuple[int, float]:
    """Scale from a probe, then refine once. Returns (iterations, measured median ms)."""
    probe = measure(start)
    iterations = max(1, round(start * target_ms / probe))
    refined = measure(iterations)
    iterations = max(1, round(iterations * target_ms / refined))
    return iterations, measure(iterations)


def select_candidate(medians: dict[int, float], target_ms: float = TARGET_MS) -> dict:
    """Apply the D-101 selection rule to {iterations: median server ms}."""
    smallest, largest = min(medians), max(medians)
    if medians[smallest] > target_ms:
        return {"chosen": None, "reason": f"smallest candidate {smallest} median above target"}
    if medians[largest] < target_ms:
        return {"chosen": None, "reason": f"largest candidate {largest} median below target"}
    chosen = min(medians, key=lambda n: (abs(medians[n] - target_ms), n))
    return {"chosen": chosen, "reason": "median closest to target"}


def measured_durations(durations_by_start: list[tuple[int, float]]) -> list[float]:
    """Durations (ms) of the measured requests: sort by start, drop the warm-up.
    Exactly WARMUP + MEASURED spans are required, so stray traffic is caught."""
    if len(durations_by_start) != WARMUP + MEASURED:
        raise ValueError(
            f"expected {WARMUP + MEASURED} checker spans, got {len(durations_by_start)}"
        )
    ordered = sorted(durations_by_start)
    return [d for _, d in ordered[WARMUP:]]


def describe(values: list[float]) -> dict:
    ordered = sorted(values)

    def q(p: float) -> float:
        return ordered[min(len(ordered) - 1, max(0, int(-(-p * len(ordered) // 100)) - 1))]

    return {
        "n": len(values),
        "median_ms": statistics.median(values),
        "mean_ms": statistics.fmean(values),
        "p05_ms": q(5),
        "p95_ms": q(95),
        "min_ms": ordered[0],
        "max_ms": ordered[-1],
    }


# --- inside the loadgen container -------------------------------------------------


def send(n: int, url: str, prompts_path: Path) -> dict:
    import httpx

    from blastradius.loadgen import prompts as prompt_set

    prompts = prompt_set.load(prompts_path)
    statuses: Counter[str] = Counter()
    start = time.time()
    with httpx.Client(timeout=10) as client:
        for i in range(n):
            try:
                resp = client.post(url, json={"prompt": prompts[i % len(prompts)].text})
                statuses[str(resp.status_code)] += 1
            except httpx.HTTPError as exc:
                statuses[f"error:{type(exc).__name__}"] += 1
    return {"sent": n, "start": start, "end": time.time(), "statuses": dict(statuses)}


# --- host side ---------------------------------------------------------------------


def _wait_checker(iterations: int, timeout_s: float = 60.0) -> None:
    import httpx

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        health = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", "blastradius-checker-1"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if health == "healthy":
            cfg = httpx.get(CHECKER_ADMIN + "/admin/config", timeout=5).json()
            if cfg["cpu_iterations"] != iterations:
                raise RuntimeError(f"checker reports {cfg['cpu_iterations']}, wanted {iterations}")
            return
        time.sleep(1)
    raise RuntimeError("checker not healthy")


def recreate_checker(iterations: int | None) -> None:
    """Recreate the checker container; None restores the compose default."""
    env = dict(os.environ)
    env.pop("CHECKER_CPU_ITERATIONS", None)
    if iterations is not None:
        env["CHECKER_CPU_ITERATIONS"] = str(iterations)
    subprocess.run(
        [*COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "checker"],
        check=True,
        env=env,
        capture_output=True,
    )


def _checker_spans(start: float, end: float) -> list[tuple[int, float]]:
    import httpx

    from blastradius.jaeger import JaegerClient

    with httpx.Client(timeout=60) as http:
        spans = JaegerClient(http).find_traces("checker", start, end, limit=2000)
    return [
        (s.start_ns, (s.end_ns - s.start_ns) / 1e6)
        for s in spans
        if s.service == "checker" and s.name == "POST /classify" and s.kind == "2"
    ]


def sweep(out: Path, candidates: tuple[int, ...] = CANDIDATES) -> dict:
    from blastradius.scripts.hostmon import Recorder, parse_vmstat_timed, steal_summary

    out.mkdir(parents=True, exist_ok=True)
    rec = Recorder(out).start()
    results = {}
    try:
        for n in candidates:
            recreate_checker(n)
            _wait_checker(n)
            proc = subprocess.run(
                [
                    *COMPOSE,
                    "exec",
                    "-T",
                    "loadgen",
                    "python",
                    "-m",
                    "blastradius.scripts.calibrate_checker",
                    "send",
                    "--n",
                    str(WARMUP + MEASURED),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            sent = json.loads(proc.stdout)
            time.sleep(SPAN_EXPORT_WAIT_S)
            spans = _checker_spans(sent["start"] - 1, sent["end"] + 1)
            durations = measured_durations(spans)
            inproc = subprocess.run(
                [
                    *COMPOSE,
                    "exec",
                    "-T",
                    "checker",
                    "python",
                    "-m",
                    "blastradius.scripts.calibrate_checker",
                    "inprocess",
                    "--iterations",
                    str(n),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            results[n] = {
                "server_span": describe(durations),
                "statuses": sent["statuses"],
                "window": [sent["start"], sent["end"]],
                "inprocess_cpu_work_median_ms": json.loads(inproc.stdout)["median_ms"],
            }
            print(json.dumps({"iterations": n, **results[n]["server_span"]}), flush=True)
    finally:
        rec.stop()
        recreate_checker(None)
    vm = parse_vmstat_timed((out / "vmstat.txt").read_text().splitlines())
    for r in results.values():
        r["steal"] = steal_summary(vm, r["window"][0], r["window"][1])
    first = min(r["window"][0] for r in results.values())
    last = max(r["window"][1] for r in results.values())
    medians = {n: r["server_span"]["median_ms"] for n, r in results.items()}
    summary = {
        "rule": "D-101",
        "target_ms": TARGET_MS,
        "warmup": WARMUP,
        "measured": MEASURED,
        "candidates": {str(n): r for n, r in results.items()},
        "selection": select_candidate(medians),
        "steal_whole_sweep": steal_summary(vm, first, last),
    }
    (out / "calibration.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.calibrate_checker")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sw = sub.add_parser("sweep", help="host: full D-101 sweep")
    sw.add_argument("--out", type=Path, required=True)
    se = sub.add_parser("send", help="loadgen container: sequential /classify requests")
    se.add_argument("--n", type=int, default=WARMUP + MEASURED)
    se.add_argument("--url", default="http://checker:8001/classify")
    se.add_argument("--prompts", type=Path, default=Path("data/prompts.jsonl"))
    ip = sub.add_parser("inprocess", help="checker container: cpu_work median only")
    ip.add_argument("--iterations", type=int, required=True)
    args = parser.parse_args()
    if args.cmd == "sweep":
        summary = sweep(args.out)
        print(json.dumps(summary["selection"]))
    elif args.cmd == "send":
        print(json.dumps(send(args.n, args.url, args.prompts)))
    else:
        print(json.dumps({"iterations": args.iterations, "median_ms": measure_ms(args.iterations)}))


if __name__ == "__main__":
    main()
