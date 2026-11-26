"""Find the checker CPU iteration count for a target median time (step 10).

Run inside the checker container with no load:
  docker compose -f deploy/compose.yaml exec checker \
      python -m blastradius.scripts.calibrate_checker
A number measured on another machine (for example a Mac) is not used.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from collections.abc import Callable

from blastradius.checker.scoring import cpu_work

TARGET_MS = 5.0


def measure_ms(iterations: int, repeats: int = 200) -> float:
    """Median wall time of cpu_work in milliseconds."""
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target-ms", type=float, default=TARGET_MS)
    args = parser.parse_args()
    iterations, median = iterations_for_target(measure_ms, args.target_ms)
    print(json.dumps({"iterations": iterations, "median_ms": round(median, 3)}))


if __name__ == "__main__":
    main()
