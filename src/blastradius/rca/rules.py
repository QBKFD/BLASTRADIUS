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

from dataclasses import dataclass, replace

from blastradius.rca.features import Evidence, baseline_window
from blastradius.rca.recording import View
from blastradius.rca.topology import V02, Topology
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
    # v0.2 (D-179): block share and queue depth are read on their own, not only
    # when no error rule fired. Off in the frozen v0.1 defaults (D-171).
    independent_output_rules: bool = False
    block_shift: float = 0.02  # change in a block share (untuned default)
    queue_rise: float = 20.0  # rise of a queue gauge, messages (untuned default)


V02_RULE_PARAMS = RuleParams(independent_output_rules=True)
# v0.2 freeze (D-188, D-190): the D-167 selection on the dev set, both views.
V02_FROZEN_RULE_PARAMS = replace(V02_RULE_PARAMS, share_rise=0.1, block_shift=0.05)
BLOCK_KEY_ENDINGS = ("verdict=block", "decision=blocked")


def default_params(topology: Topology) -> RuleParams:
    """Defaults per system: v0.1 keeps RuleParams() (D-171)."""
    return V02_RULE_PARAMS if topology is V02 else RuleParams()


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
    elif p.independent_output_rules:
        # v0.2: a change in a block share fires on its own (D-179).
        block = max(
            (
                abs(fw[k] - fb[k])
                for k in fw
                if k.startswith(("attr:", "m_attr:")) and k.endswith(BLOCK_KEY_ENDINGS)
                and k in fb
            ),
            default=0.0,
        )  # fmt: skip
        if block >= p.block_shift:
            fired.append((4, "misconfiguration", block))
    # 5 latency, typed by container data
    lat = max(
        (r for r in (_ratio(fb, fw, "latency_p50"), _ratio(fb, fw, "m_latency_mean")) if r),
        default=0.0,
    )
    cpu_r = _ratio(fb, fw, "d_cpu")
    cpu_high = cpu_r is not None and cpu_r >= p.cpu_ratio and fw["d_cpu"] >= p.cpu_min_pct
    mem_high = fw.get("d_mem_frac", 0.0) >= p.mem_frac
    resource = "cpu_saturation" if cpu_high else "memory_saturation" if mem_high else None
    queue = 0.0
    if p.independent_output_rules:
        # v0.2: a queue that grows is a slow or stuck consumer (D-179).
        queue = max(
            (fw[k] - fb.get(k, 0.0) for k in fw if k.startswith("m_gauge:worker_queue_pending")),
            default=0.0,
        )
    if lat >= p.latency_ratio:
        fired.append((5, resource or "added_latency", lat))
    elif queue >= p.queue_rise:
        fired.append((5, resource or "added_latency", queue / p.queue_rise))
    elif resource is not None:
        fired.append((6, resource, cpu_r if cpu_high else fw["d_mem_frac"]))
    return fired


def rule_features(view: View, incident_time: float, p: RuleParams) -> dict:
    """Per component (baseline features, incident features, has server spans).
    Depends on the windows only (baseline_s, gap_s), not on the thresholds, so the
    tuning search computes it once per run."""
    ev = Evidence(view)
    b0, b1 = baseline_window(incident_time, p.baseline_s, p.gap_s, view.analysis_start)
    return {
        c: (ev.features(c, b0, b1), ev.features(c, incident_time, view.end),
            ev.has_server_spans[c])
        for c in view.topology.rule_order
    }  # fmt: skip


def diagnose(view: View, incident_time: float, params: RuleParams | None = None) -> Diagnosis:
    p = params or default_params(view.topology)
    return diagnose_from_features(rule_features(view, incident_time, p), p, view.topology)


def diagnose_from_features(feats: dict, p: RuleParams, topo: Topology) -> Diagnosis:
    fired: dict[str, list[tuple]] = {
        c: component_rules(fb, fw, p, has_server) for c, (fb, fw, has_server) in feats.items()
    }
    # Blame the deepest components that fired: a component is ranked only if none
    # of the components it calls (directly or not) fired. On v0.1 this is "callees
    # first, the gateway only if no callee fired" (D-139).
    roots = [
        c for c in topo.rule_order
        if fired[c] and not any(fired.get(d) for d in topo.descendants(c))
    ]  # fmt: skip
    ranked = sorted((prio, -s, c, t) for c in roots for prio, t, s in fired[c])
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
