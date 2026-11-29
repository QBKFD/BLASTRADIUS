"""Rule baseline (PLAN.md stage 3; rules written from the symptoms in FAULTS.md).

Hand-written rules that compare the incident window [incident, view end) with a
baseline window before the incident. Callees of the entry point (redis, checker,
mock_llm) are checked first; the gateway is blamed only if no callee rule fires,
because its errors and latency are expected to follow from its dependencies.

Per component, rules in priority order:
  1. unavailable       calls fail with connection errors and the component serves
                       (almost) none of them; or its metric series stop, `up` goes
                       to 0, or its container disappears (full view)
  2. rate_limited      share of 429 rises
  3. error_responses   share of 5xx rises
  4. misconfiguration  the share of some categorical output (span attribute or
                       counter label value) shifts, with no errors
  5. latency           median latency rises; typed cpu_saturation or
                       memory_saturation when container data shows it, else
                       added_latency
  6. resource only     container CPU or memory saturated without the above

The thresholds are untuned defaults (D-139). Nothing here was fitted to data.
"""

from __future__ import annotations

from dataclasses import dataclass

from blastradius.rca.features import Evidence, baseline_window
from blastradius.rca.recording import View
from blastradius.rca.topology import CALLEES, ENTRY
from blastradius.rca.types import NO_FAULT, Candidate, Diagnosis


@dataclass(frozen=True)
class RuleParams:
    baseline_s: float = 100.0
    gap_s: float = 5.0  # baseline ends this long before the incident (D-140)
    share_rise: float = 0.3  # conn errors, 5xx, categorical shift
    throttle_rise: float = 0.1  # 429
    served_ratio_max: float = 0.2  # "serves almost none of its calls"
    present_max: float = 0.2  # metric series or container counted as gone
    up_max: float = 0.5
    latency_ratio: float = 2.0
    cpu_ratio: float = 2.0
    cpu_min_pct: float = 50.0
    mem_frac: float = 0.9


def _rise(fb: dict, fw: dict, key: str) -> float | None:
    if key not in fw:
        return None
    return fw[key] - fb.get(key, 0.0)


def _gone(fb: dict, fw: dict, key: str, limit: float) -> bool:
    return fb.get(key, 0.0) >= 0.8 and key in fw and fw[key] <= limit


def _ratio(fb: dict, fw: dict, key: str) -> float | None:
    if key not in fb or key not in fw or fb[key] <= 0:
        return None
    return fw[key] / fb[key]


def component_rules(fb: dict, fw: dict, p: RuleParams, has_server: bool) -> list[tuple]:
    """Fired rules for one component as (priority, fault_type, strength)."""
    fired: list[tuple] = []
    # 1 unavailable
    conn = _rise(fb, fw, "conn_err_share")
    not_serving = not has_server or fw.get("served_ratio", 1.0) <= p.served_ratio_max
    stopped = (
        _gone(fb, fw, "m_present", p.present_max)
        or _gone(fb, fw, "m_up", p.up_max)
        or _gone(fb, fw, "d_present", p.present_max)
    )
    if (conn is not None and conn >= p.share_rise and not_serving) or stopped:
        fired.append((1, "unavailable", max(conn or 0.0, 1.0 if stopped else 0.0)))
    # 2 rate limited
    thr = max(
        (r for r in (_rise(fb, fw, "throttle_share"), _rise(fb, fw, "m_throttle_share")) if r),
        default=0.0,
    )
    if thr >= p.throttle_rise:
        fired.append((2, "rate_limited", thr))
    # 3 error responses
    err = max(
        (r for r in (_rise(fb, fw, "err5xx_share"), _rise(fb, fw, "m_err5xx_share")) if r),
        default=0.0,
    )
    if err >= p.share_rise:
        fired.append((3, "error_responses", err))
    # 4 misconfiguration: a categorical output shifts, no errors
    shift = max(
        (abs(fw[k] - fb[k]) for k in fw if k.startswith(("attr:", "m_attr:")) and k in fb),
        default=0.0,
    )
    if shift >= p.share_rise and not fired:
        fired.append((4, "misconfiguration", shift))
    # 5 latency, typed by container data
    lat = max(
        (r for r in (_ratio(fb, fw, "latency_p50"), _ratio(fb, fw, "m_latency_mean")) if r),
        default=0.0,
    )
    cpu_r = _ratio(fb, fw, "d_cpu")
    cpu_high = cpu_r is not None and cpu_r >= p.cpu_ratio and fw["d_cpu"] >= p.cpu_min_pct
    mem_high = fw.get("d_mem_frac", 0.0) >= p.mem_frac
    resource = "cpu_saturation" if cpu_high else "memory_saturation" if mem_high else None
    if lat >= p.latency_ratio:
        fired.append((5, resource or "added_latency", lat))
    elif resource is not None:
        fired.append((6, resource, cpu_r if cpu_high else fw["d_mem_frac"]))
    return fired


def diagnose(view: View, incident_time: float, params: RuleParams | None = None) -> Diagnosis:
    p = params or RuleParams()
    ev = Evidence(view)
    b0, b1 = baseline_window(incident_time, p.baseline_s, p.gap_s, view.analysis_start)
    fired: dict[str, list[tuple]] = {}
    for c in (*CALLEES[ENTRY], ENTRY):
        fb = ev.features(c, b0, b1)
        fw = ev.features(c, incident_time, view.end)
        fired[c] = component_rules(fb, fw, p, ev.has_server_spans[c])
    leaves = [(prio, -s, c, t) for c in CALLEES[ENTRY] for prio, t, s in fired[c]]
    if leaves:
        ranked = sorted(leaves)
    else:
        ranked = sorted((prio, -s, ENTRY, t) for prio, t, s in fired[ENTRY])
    candidates: list[Candidate] = []
    for *_, c, t in ranked:
        cand = Candidate(c, t)
        if cand not in candidates:
            candidates.append(cand)
    if not candidates:
        candidates = [NO_FAULT]
    return Diagnosis(
        tuple(candidates),
        evidence={c: [(t, round(s, 4)) for _, t, s in f] for c, f in fired.items()},
    )
