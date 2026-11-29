"""Statistics for the evaluation (PLAN.md "Planned metrics", D-052).

Wilson intervals for single proportions, the exact McNemar test for paired top-1
correctness, Holm correction over the test family, and a paired bootstrap CI for
an accuracy difference. Pure Python, no SciPy.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

Z95 = 1.959963984540054


@dataclass(frozen=True)
class Proportion:
    k: int
    n: int
    p: float | None
    lo: float | None
    hi: float | None


def wilson(k: int, n: int, z: float = Z95) -> Proportion:
    """Wilson score interval. n = 0 gives no estimate."""
    if not 0 <= k <= n:
        raise ValueError("need 0 <= k <= n")
    if n == 0:
        return Proportion(k, n, None, None, None)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return Proportion(k, n, p, max(0.0, centre - half), min(1.0, centre + half))


@dataclass(frozen=True)
class McNemar:
    b: int  # method right, baseline wrong
    c: int  # method wrong, baseline right
    p_value: float


def mcnemar_exact(method: Sequence[bool], baseline: Sequence[bool]) -> McNemar:
    """Two-sided exact McNemar test on paired correctness: binomial test of the
    discordant pairs against 0.5."""
    if len(method) != len(baseline):
        raise ValueError("paired samples must have the same length")
    b = sum(1 for m, r in zip(method, baseline, strict=True) if m and not r)
    c = sum(1 for m, r in zip(method, baseline, strict=True) if r and not m)
    n = b + c
    if n == 0:
        return McNemar(b, c, 1.0)
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2**n
    return McNemar(b, c, min(1.0, 2 * tail))


def holm(p_values: dict[str, float], alpha: float = 0.05) -> dict[str, dict]:
    """Holm step-down adjusted p-values and decisions."""
    order = sorted(p_values, key=lambda k: (p_values[k], k))
    m = len(order)
    out: dict[str, dict] = {}
    running = 0.0
    for i, key in enumerate(order):
        running = max(running, min(1.0, (m - i) * p_values[key]))
        out[key] = {"p": p_values[key], "p_holm": running, "reject": running <= alpha}
    return out


def paired_bootstrap_diff(
    method: Sequence[bool],
    baseline: Sequence[bool],
    resamples: int = 10_000,
    seed: int = 0,
    level: float = 0.95,
) -> dict:
    """Accuracy difference (method - baseline) with a percentile CI from resampling
    runs with replacement (pairs kept together)."""
    if len(method) != len(baseline) or not method:
        raise ValueError("need paired, non-empty samples")
    n = len(method)
    d = [int(m) - int(r) for m, r in zip(method, baseline, strict=True)]
    rng = random.Random(seed)
    stats = sorted(sum(d[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    lo_i = math.floor((1 - level) / 2 * resamples)
    hi_i = math.ceil((1 + level) / 2 * resamples) - 1
    return {
        "diff": sum(d) / n,
        "lo": stats[lo_i],
        "hi": stats[min(hi_i, resamples - 1)],
        "resamples": resamples,
        "seed": seed,
    }
