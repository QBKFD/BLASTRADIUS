"""Statistical method: per-component anomaly scores ranked with call-graph
ordering (PLAN.md stage 3, D-141 to D-144).

1. Split the baseline window and the incident window into bins of `bin_s`.
2. For every component and feature (features.py), compute the feature per bin.
   z = direction x (mean over incident bins - mean over baseline bins) / sd over
   baseline bins, with a floor on the sd.
3. A component's score is its largest z over the scored features; it is anomalous
   if the score is at least `z_threshold`.
4. Call-graph ordering: anomalous components with no anomalous callee come first,
   then other anomalous components, each group by score. Then "none". Then the
   remaining components by score.
5. Fault type of a component: the type of its highest-z feature group. Latency is
   typed cpu_saturation or memory_saturation when the container feature for that
   resource is also anomalous, else added_latency.

Request rates (served, called, metric) are not scored: they are set by the caller
(a callee's traffic falls when an upstream step fails). They still show in the
evidence. Every threshold and floor is an untuned default.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass

from blastradius.rca.features import Evidence, baseline_window
from blastradius.rca.recording import View
from blastradius.rca.types import NO_FAULT, Candidate, Diagnosis

LATENCY = "latency"  # resolved to a fault type per component

# feature -> (direction, fault type group, floor kind); direction 0 = two-sided
SCORED: dict[str, tuple[int, str, str]] = {
    "served_ratio": (-1, "unavailable", "share"),
    "conn_err_share": (1, "unavailable", "share"),
    "m_present": (-1, "unavailable", "share"),
    "m_up": (-1, "unavailable", "share"),
    "d_present": (-1, "unavailable", "share"),
    "err5xx_share": (1, "error_responses", "share"),
    "m_err5xx_share": (1, "error_responses", "share"),
    "throttle_share": (1, "rate_limited", "share"),
    "m_throttle_share": (1, "rate_limited", "share"),
    "timeout_share": (1, LATENCY, "share"),
    "latency_p50": (1, LATENCY, "time"),
    "m_latency_mean": (1, LATENCY, "time"),
    "excl_p50": (1, LATENCY, "time"),
    "d_cpu": (1, "cpu_saturation", "cpu"),
    "d_mem_frac": (1, "memory_saturation", "share"),
}
CATEGORICAL_PREFIXES = ("attr:", "m_attr:")
# v0.2 queue gauges (D-178, D-179): a rise is scored as latency, typed by the
# container's resources like any latency feature. v0.1 recordings have none.
GAUGE_PREFIX = "m_gauge:"


@dataclass(frozen=True)
class StatParams:
    baseline_s: float = 100.0
    gap_s: float = 5.0
    bin_s: float = 10.0
    min_bin_fraction: float = 0.5  # a partial last bin shorter than this is dropped
    min_baseline_bins: int = 3
    z_threshold: float = 3.0
    share_sd_floor: float = 0.02
    rel_sd_floor: float = 0.05  # times and CPU: fraction of the baseline mean
    time_sd_floor_s: float = 0.001
    cpu_sd_floor_pct: float = 1.0
    count_sd_floor: float = 1.0  # queue gauges, messages (v0.2)


# v0.2 freeze (D-188, D-190): the D-167 selection on the dev set, per view.
V02_FROZEN_STAT_PARAMS = {
    "full": StatParams(z_threshold=2.5, bin_s=5.0, share_sd_floor=0.05),
    "app_only": StatParams(z_threshold=2.5, share_sd_floor=0.05),
}


def spec(feature: str) -> tuple[int, str, str] | None:
    if feature in SCORED:
        return SCORED[feature]
    if feature.startswith(CATEGORICAL_PREFIXES):
        return (0, "misconfiguration", "share")
    if feature.startswith(GAUGE_PREFIX):
        return (1, LATENCY, "count")
    return None


def bins(t0: float, t1: float, p: StatParams) -> list[tuple[float, float]]:
    out = []
    t = t0
    while t < t1:
        e = min(t + p.bin_s, t1)
        if e - t >= p.min_bin_fraction * p.bin_s:
            out.append((t, e))
        t = e
    return out


def _floor(kind: str, mean: float, p: StatParams) -> float:
    if kind == "share":
        return p.share_sd_floor
    if kind == "time":
        return max(p.time_sd_floor_s, p.rel_sd_floor * abs(mean))
    if kind == "count":
        return max(p.count_sd_floor, p.rel_sd_floor * abs(mean))
    return max(p.cpu_sd_floor_pct, p.rel_sd_floor * abs(mean))


def zscores(
    ev: Evidence, c: str, base_bins: list, inc_bins: list, p: StatParams
) -> dict[str, float]:
    base = [ev.features(c, a, b) for a, b in base_bins]
    inc = [ev.features(c, a, b) for a, b in inc_bins]
    names = {k for f in base + inc for k in f}
    out: dict[str, float] = {}
    for name in sorted(names):
        s = spec(name)
        if s is None:
            continue
        direction, _, kind = s
        bv = [f[name] for f in base if name in f]
        iv = [f[name] for f in inc if name in f]
        if len(bv) < p.min_baseline_bins or not iv:
            continue
        mean = statistics.fmean(bv)
        sd = max(statistics.stdev(bv), _floor(kind, mean, p))
        diff = (statistics.fmean(iv) - mean) / sd
        out[name] = abs(diff) if direction == 0 else direction * diff
    return out


def type_scores(z: dict[str, float], threshold: float) -> dict[str, float]:
    """Best z per fault type, latency resolved by the resource features."""
    groups: dict[str, float] = {}
    for name, value in z.items():
        group = spec(name)[1]
        groups[group] = max(groups.get(group, -math.inf), value)
    if LATENCY in groups:
        lat = groups.pop(LATENCY)
        if groups.get("cpu_saturation", -math.inf) >= threshold:
            groups["cpu_saturation"] = max(groups["cpu_saturation"], lat)
        elif groups.get("memory_saturation", -math.inf) >= threshold:
            groups["memory_saturation"] = max(groups["memory_saturation"], lat)
        else:
            groups["added_latency"] = lat
    return groups


def diagnose(view: View, incident_time: float, params: StatParams | None = None) -> Diagnosis:
    p = params or StatParams()
    COMPONENTS = view.topology.components
    CALLEES = view.topology.callees
    ev = Evidence(view)
    b0, b1 = baseline_window(incident_time, p.baseline_s, p.gap_s, view.analysis_start)
    base_bins = bins(b0, b1, p)
    inc_bins = bins(incident_time, view.end, p)
    z = {c: zscores(ev, c, base_bins, inc_bins, p) for c in COMPONENTS}
    types = {c: type_scores(z[c], p.z_threshold) for c in COMPONENTS}
    score = {c: max(types[c].values(), default=-math.inf) for c in COMPONENTS}
    anomalous = {c for c in COMPONENTS if score[c] >= p.z_threshold}

    def by_score(cs):
        return sorted(cs, key=lambda c: (-score[c], COMPONENTS.index(c)))

    roots = [c for c in anomalous if not any(k in anomalous for k in CALLEES.get(c, ()))]
    others = [c for c in anomalous if c not in roots]
    candidates: list[Candidate] = []
    for c in by_score(roots) + by_score(others):
        for t, v in sorted(types[c].items(), key=lambda kv: -kv[1]):
            if v >= p.z_threshold:
                candidates.append(Candidate(c, t))
    candidates.append(NO_FAULT)
    for c in by_score(set(COMPONENTS) - anomalous):
        if types[c]:
            best = max(types[c].items(), key=lambda kv: kv[1])[0]
            candidates.append(Candidate(c, best))
    evidence = {
        c: {
            "score": None if math.isinf(score[c]) else round(score[c], 2),
            "top": sorted(((k, round(v, 2)) for k, v in z[c].items()), key=lambda kv: -kv[1])[:5],
        }
        for c in COMPONENTS
    }
    evidence["bins"] = {"baseline": len(base_bins), "incident": len(inc_bins)}
    return Diagnosis(tuple(candidates), evidence=evidence)
