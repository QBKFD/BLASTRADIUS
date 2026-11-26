"""Analysis for the baseline noise check (step 12). Collection (vmstat, docker
stats, Jaeger export) is written with the stage 2 recorder and runs on the
server; this module only computes the numbers in the PLAN.md done test."""

from __future__ import annotations

import statistics
from collections import defaultdict

from blastradius.loadgen.runner import percentile

WINDOW_S = 60.0


def window_percentiles(
    samples: list[tuple[float, float]], start: float, end: float, window_s: float = WINDOW_S
) -> list[dict]:
    """Per-window p50/p95/p99 of (timestamp, duration_ms) samples in [start, end)."""
    n_windows = int((end - start) // window_s)
    buckets: dict[int, list[float]] = defaultdict(list)
    for ts, dur in samples:
        if start <= ts < start + n_windows * window_s:
            buckets[int((ts - start) // window_s)].append(dur)
    out = []
    for i in range(n_windows):
        values = buckets.get(i, [])
        out.append(
            {
                "window": i,
                "count": len(values),
                "p50": percentile(values, 50),
                "p95": percentile(values, 95),
                "p99": percentile(values, 99),
            }
        )
    return out


def variation(windows: list[dict]) -> dict:
    """Variance and coefficient of variation of p50/p95/p99 across windows."""
    out = {}
    for key in ("p50", "p95", "p99"):
        values = [w[key] for w in windows if w[key] is not None]
        if len(values) < 2:
            out[key] = {"variance": None, "cv": None}
            continue
        mean = statistics.fmean(values)
        var = statistics.variance(values)
        out[key] = {"variance": var, "cv": (var**0.5) / mean if mean else None}
    return out


def parse_vmstat_steal(lines: list[str]) -> list[float]:
    """Steal column ("st") from `vmstat 1` output; header lines are skipped. A
    timestamp prefix added by the collector is allowed: the column is located by
    its position from the right in the header."""
    steal: list[float] = []
    offset_from_right = None
    for line in lines:
        parts = line.split()
        if "st" in parts and "us" in parts:
            offset_from_right = len(parts) - parts.index("st")
            continue
        if offset_from_right is None or not parts or not parts[-1].isdigit():
            continue
        steal.append(float(parts[-offset_from_right]))
    return steal


def trace_completeness(loadgen_ids: set[str], traced_ids: set[str]) -> float:
    """Share of loadgen request ids found in Jaeger (done test: at least 0.99)."""
    if not loadgen_ids:
        return 0.0
    return len(loadgen_ids & traced_ids) / len(loadgen_ids)
