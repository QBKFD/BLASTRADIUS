"""LLM method: evidence summary, prompt, answer schema and strict parser (PLAN.md
stage 3; D-151 to D-154). No API call is made here except through `BudgetGuard`.

The summary reports raw numbers per component for the baseline and the incident
window (the same features the other methods read), the incident window over time,
client call errors and the loadgen status mix. It reports values, not anomaly
scores or rule verdicts, so the model does its own reasoning. It carries the same
topology description as the other methods and nothing about the fault catalog.

An answer that does not parse, a refusal and a `max_tokens` stop count as a wrong
diagnosis and are not re-run (D-061).
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from blastradius.llm.budget import BudgetGuard, LLMClient, Usage
from blastradius.rca.features import Evidence, baseline_window
from blastradius.rca.recording import FULL, View
from blastradius.rca.topology import V01, Topology
from blastradius.rca.types import (
    CANDIDATE_COMPONENTS,
    FAULT_TYPES,
    Candidate,
    Diagnosis,
    candidate_components,
)

DEV_MODEL = "claude-haiku-5-5"
MAX_TOKENS = 8000  # D-061
EFFORT = "low"  # D-061
MAX_CANDIDATES = 5


def _system_prompt(components: tuple[str, ...]) -> str:
    return f"""You localise the root cause of an incident in a small microservice system.

An incident is known to have started at time 0. You get monitoring evidence from
before and after that time. Decide which component caused the incident and what
kind of fault it is.

Answer with a ranked list of 1 to {MAX_CANDIDATES} candidates, most likely first.
Each candidate is a component and a fault type from these lists:
- components: {", ".join(components)}
- fault types: {", ".join(FAULT_TYPES)}

Use component "none" with fault type "none" if the evidence shows no fault. "none"
goes only with "none". A component's symptoms can be caused by a component it
calls, or by an earlier step in the same request. Answer only with the JSON object
the schema asks for."""


SYSTEM_PROMPT = _system_prompt(CANDIDATE_COMPONENTS)


def _answer_schema(components: tuple[str, ...]) -> dict:
    return {
        "type": "object",
        "properties": {
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "component": {"type": "string", "enum": list(components)},
                        "fault_type": {"type": "string", "enum": list(FAULT_TYPES)},
                    },
                    "required": ["component", "fault_type"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["candidates"],
        "additionalProperties": False,
    }


ANSWER_SCHEMA = _answer_schema(CANDIDATE_COMPONENTS)

FEATURE_LEGEND = """Feature names (per component, per window):
served_rate, calls_rate: server spans per second; client calls to it per second
  (for gateway, calls are load generator requests)
served_ratio: server spans / client calls
conn_err_share, timeout_share: share of calls to it that failed with a connection
  error / a timeout (no HTTP status)
err5xx_share, throttle_share: share of its responses with status >= 500 / 429
latency_p50, excl_p50: median server span duration / median time spent in the
  component itself (duration minus its own outgoing calls), seconds
attr:<key>=<value>: share of its server spans with that attribute value
m_present: share of expected scrapes that have samples for its metric series
m_up: mean of the Prometheus up series
m_rate, m_err5xx_share, m_throttle_share, m_latency_mean: the same from metrics
m_attr:<label>=<value>: share of a counter's increase with that label value
d_present: share of container stat samples where its container was running
d_cpu: mean container CPU, percent of one core; d_mem_frac: max memory / limit
A feature is missing when there was not enough data for it."""
# v0.2 adds queue gauges (D-178); the v0.1 legend stays as frozen (D-171).
FEATURE_LEGEND_V02 = FEATURE_LEGEND.replace(
    "A feature is missing",
    "m_gauge:<name>: mean of a gauge metric over the window (worker queue depth)\n"
    "A feature is missing",
)


def system_prompt(topology: Topology = V01) -> str:
    return SYSTEM_PROMPT if topology is V01 else _system_prompt(candidate_components(topology))


def answer_schema(topology: Topology = V01) -> dict:
    return ANSWER_SCHEMA if topology is V01 else _answer_schema(candidate_components(topology))


def feature_legend(topology: Topology = V01) -> str:
    return FEATURE_LEGEND if topology is V01 else FEATURE_LEGEND_V02


# Summary variants for prompt tuning (D-169). V1 is the D-151 summary; V2 and V3
# each add one block to it.
V1, V2, V3 = "v1", "v2", "v3"
VARIANTS = (V1, V2, V3)
V02_FROZEN_VARIANT = V2  # v0.2 freeze (D-188, D-190): the D-169 selection
VARIANT_NAMES = {V1: "baseline", V2: "baseline + span trees", V3: "baseline + table"}
TABLE_FEATURES = (
    "calls_rate",
    "served_ratio",
    "err5xx_share",
    "conn_err_share",
    "timeout_share",
    "throttle_share",
    "latency_p50",
    "excl_p50",
    "m_up",
    "d_present",
    "d_cpu",
    "d_mem_frac",
)
MAX_TREE_SHAPES = 8


def prompt_sha256(variant: str = V1, topology: Topology = V01) -> str:
    """Hash of the fixed prompt parts, for the freeze entry (PLAN.md design rule 4).
    V1 keeps the hash it had before variants existed; v0.1 hashes are unchanged by
    the topology parameter (D-179)."""
    parts = {
        "system": system_prompt(topology),
        "schema": answer_schema(topology),
        "legend": feature_legend(topology),
    }
    if topology is not V01:
        parts["topology"] = topology.describe()
    if variant != V1:
        parts["variant"] = variant
    blob = json.dumps(parts, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


@dataclass(frozen=True)
class SummaryParams:
    token_budget: int = 20_000  # summary only (D-152)
    chars_per_token: float = 3.0  # local estimate; the guard counts exactly (D-152)
    baseline_s: float = 100.0
    gap_s: float = 5.0
    timeline_bin_s: float = 30.0
    timeline_features: tuple[str, ...] = (
        "served_rate",
        "calls_rate",
        "err5xx_share",
        "conn_err_share",
        "latency_p50",
    )
    max_error_lines: int = 20


def estimate_tokens(text: str, chars_per_token: float) -> int:
    return math.ceil(len(text) / chars_per_token)


def _num(v: float) -> str:
    if v == 0:
        return "0"
    if abs(v) >= 100:
        return f"{v:.0f}"
    if abs(v) >= 1:
        return f"{v:.2f}"
    return f"{v:.3g}"


def _val(f: dict, key: str) -> str:
    return _num(f[key]) if key in f else "-"


def _component_section(ev: Evidence, b: tuple, w: tuple) -> list[str]:
    lines = ["## Per-component values: baseline -> incident"]
    for c in ev.topology.components:
        fb, fw = ev.features(c, *b), ev.features(c, *w)
        lines.append(f"### {c}")
        for key in sorted(set(fb) | set(fw)):
            if key.startswith(("attr:", "m_attr:")) and fb.get(key, 0) == fw.get(key, 0) == 0:
                continue
            if key == "served_rate" and not ev.has_server_spans[c]:
                continue  # no server spans at all (redis): 0 would mislead
            lines.append(f"{key}: {_val(fb, key)} -> {_val(fw, key)}")
    return lines


def _table_section(ev: Evidence, b: tuple, w: tuple) -> list[str]:
    """V3: one row per component and feature; plain numbers (D-169)."""
    lines = [
        "## Per-component before/after table",
        "| component | feature | baseline | incident | incident - baseline |",
        "|---|---|---|---|---|",
    ]
    for c in ev.topology.components:
        fb, fw = ev.features(c, *b), ev.features(c, *w)
        for key in TABLE_FEATURES:
            if key not in fb and key not in fw:
                continue
            diff = _num(fw[key] - fb[key]) if key in fb and key in fw else "-"
            lines.append(f"| {c} | {key} | {_val(fb, key)} | {_val(fw, key)} | {diff} |")
    return lines


def _shape(span, children: dict) -> tuple:
    kids = sorted(_shape(k, children) for k in children.get(span.span_id, ()))
    return (span.service, span.kind, span.name, tuple(kids))


def _walk(span, children: dict, depth: int, out: list) -> None:
    """Nodes in canonical order (children sorted by shape), so positions line up
    across traces of the same shape."""
    out.append((depth, span))
    kids = sorted(children.get(span.span_id, ()), key=lambda k: _shape(k, children))
    for k in kids:
        _walk(k, children, depth + 1, out)


def _tree_section(view: View, b: tuple, w: tuple, max_shapes: int = MAX_TREE_SHAPES) -> list[str]:
    """V2: traces grouped by tree shape, baseline -> incident (D-169)."""
    by_trace: dict[str, list] = defaultdict(list)
    for sp in view.spans:
        by_trace[sp.trace_id].append(sp)
    counts: dict[tuple, dict[str, int]] = defaultdict(lambda: {"b": 0, "w": 0})
    nodes: dict[tuple, dict[str, list]] = defaultdict(lambda: {"b": [], "w": []})
    labels: dict[tuple, list] = {}
    for spans in by_trace.values():
        ids = {s.span_id for s in spans}
        children: dict[str, list] = defaultdict(list)
        roots = []
        for s in spans:
            if s.parent_span_id and s.parent_span_id in ids:
                children[s.parent_span_id].append(s)
            else:
                roots.append(s)
        for root in roots:
            if b[0] <= root.start < b[1]:
                win = "b"
            elif w[0] <= root.start < w[1]:
                win = "w"
            else:
                continue
            shape = _shape(root, children)
            counts[shape][win] += 1
            walked: list = []
            _walk(root, children, 0, walked)
            labels.setdefault(shape, [(d, f"{s.service} {s.kind} {s.name}") for d, s in walked])
            nodes[shape][win].append([(s.duration, s.status == "error") for _, s in walked])
    top = sorted(counts, key=lambda k: (-max(counts[k].values()), repr(k)))[:max_shapes]
    top.sort(key=lambda k: (-counts[k]["w"], -counts[k]["b"], repr(k)))
    lb, lw = max(b[1] - b[0], 1e-9), max(w[1] - w[0], 1e-9)
    lines = [
        "## Request span trees, baseline -> incident",
        "Per shape: traces per second. Per node: median duration (s), share of spans "
        "with status error.",
    ]
    if not top:
        lines.append("none")
    for i, shape in enumerate(top, start=1):
        cb, cw = counts[shape]["b"], counts[shape]["w"]
        lines.append(f"### shape {i}: {_num(cb / lb)} -> {_num(cw / lw)} traces/s")
        for pos, (depth, label) in enumerate(labels[shape]):
            cols = []
            for win in ("b", "w"):
                vals = [t[pos] for t in nodes[shape][win]]
                if not vals:
                    cols.append(("-", "-"))
                    continue
                med = statistics.median(v[0] for v in vals)
                err = sum(v[1] for v in vals) / len(vals)
                cols.append((_num(med), _num(err)))
            lines.append(
                f"{'  ' * depth}{label}: {cols[0][0]} -> {cols[1][0]} s, "
                f"error {cols[0][1]} -> {cols[1][1]}"
            )
    return lines


def _timeline_section(ev: Evidence, incident: float, end: float, p: SummaryParams) -> list[str]:
    edges = []
    t = incident
    while t < end:
        edges.append((t, min(end, t + p.timeline_bin_s)))
        t += p.timeline_bin_s
    head = " ".join(f"[{a - incident:.0f},{b - incident:.0f})" for a, b in edges)
    lines = [f"## Incident window over time, bins {head}"]
    for c in ev.topology.components:
        feats = [ev.features(c, a, b) for a, b in edges]
        for key in p.timeline_features:
            if key == "served_rate" and not ev.has_server_spans[c]:
                continue
            if any(key in f for f in feats):
                lines.append(f"{c} {key}: " + " ".join(_val(f, key) for f in feats))
    return lines


def _error_section(view: View, incident: float, p: SummaryParams) -> list[str]:
    counts: Counter = Counter()
    for sp in view.spans:
        if sp.end < incident or sp.kind != "client" or sp.status != "error":
            continue
        target = view.topology.client_target(sp.attributes) or "unknown"
        kind = ",".join(sp.exception_types()) or str(
            sp.attributes.get("http.status_code", sp.status_message or "error")
        )
        counts[(sp.service, target, kind)] += 1
    lines = ["## Failed client calls in the incident window (caller -> callee: error x count)"]
    if not counts:
        lines.append("none")
    for (caller, callee, kind), n in counts.most_common(p.max_error_lines):
        lines.append(f"{caller} -> {callee}: {kind} x {n}")
    return lines


def _loadgen_section(view: View, b: tuple, w: tuple) -> list[str]:
    def mix(t0: float, t1: float) -> Counter:
        return Counter(r.status for r in view.requests if t0 <= r.visible_ts < t1)

    mb, mw = mix(*b), mix(*w)
    lines = ["## Load generator responses by status: baseline -> incident (counts)"]
    for status in sorted(set(mb) | set(mw)):
        lines.append(f"{status}: {mb.get(status, 0)} -> {mw.get(status, 0)}")
    return lines


@dataclass(frozen=True)
class Summary:
    text: str
    estimated_tokens: int
    dropped: tuple[str, ...]


def build_summary(
    view: View,
    incident_time: float,
    params: SummaryParams | None = None,
    variant: str = V1,
) -> Summary:
    """Per-run evidence summary under the token budget. Sections are dropped from
    the lowest priority up (V2 span trees, timeline, errors, loadgen); if the rest
    is still too long it is cut at the budget with a marker. `variant` selects
    the D-169 summary variant."""
    if variant not in VARIANTS:
        raise ValueError(f"variant must be one of {VARIANTS}")
    p = params or SummaryParams()
    ev = Evidence(view)
    b = baseline_window(incident_time, p.baseline_s, p.gap_s, view.analysis_start)
    w = (incident_time, view.end)
    sources = (
        "traces, all Prometheus series including up, container stats, host stats, "
        "load generator log"
        if view.kind == FULL
        else "traces, service metrics, load generator log (no container or host data)"
    )
    head = [
        "# Incident evidence",
        f"Times are seconds relative to the incident start. Baseline window "
        f"[{b[0] - incident_time:.0f}, {b[1] - incident_time:.0f}); incident window "
        f"[0, {view.end - incident_time:.0f}].",
        f"Data sources: {sources}.",
        "",
        "## Topology",
        view.topology.describe(),
        "",
        feature_legend(view.topology),
        "",
    ]
    components = _component_section(ev, b, w)
    if variant == V3:
        components = [*_table_section(ev, b, w), "", *components]
    sections = [
        ("components", components),
        ("loadgen", _loadgen_section(view, b, w)),
        ("errors", _error_section(view, incident_time, p)),
        ("timeline", _timeline_section(ev, incident_time, view.end, p)),
    ]
    if variant == V2:
        sections.append(("span trees", _tree_section(view, b, w)))
    budget_chars = int(p.token_budget * p.chars_per_token)
    dropped: list[str] = []
    while True:
        text = "\n".join(head + [line for _, sec in sections for line in [*sec, ""]])
        if len(text) <= budget_chars or len(sections) == 1:
            break
        dropped.append(sections.pop()[0])
    if len(text) > budget_chars:
        marker = "\n[truncated to fit the evidence budget]\n"
        text = text[: max(0, budget_chars - len(marker))] + marker
        dropped.append("components (truncated)")
    return Summary(text, estimate_tokens(text, p.chars_per_token), tuple(dropped))


def build_request(
    view: View,
    incident_time: float,
    model: str = DEV_MODEL,
    params: SummaryParams | None = None,
    variant: str = V1,
) -> dict:
    """Messages API request body (D-061): effort low, max_tokens 8000, structured
    output, no sampling parameters."""
    summary = build_summary(view, incident_time, params, variant)
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system_prompt(view.topology),
        "messages": [{"role": "user", "content": summary.text}],
        "output_config": {
            "effort": EFFORT,
            "format": {"type": "json_schema", "schema": answer_schema(view.topology)},
        },
    }


@dataclass(frozen=True)
class Parsed:
    diagnosis: Diagnosis | None
    failure: str | None  # None when parsed


def parse_answer(text: str | None, stop_reason: str | None, topology: Topology = V01) -> Parsed:
    """Strict parser. Anything other than exactly the schema fails (D-153),
    including a component outside the view's topology (D-179)."""
    if stop_reason in ("max_tokens", "refusal"):
        return Parsed(None, f"stop_reason {stop_reason}")
    if not text:
        return Parsed(None, "no text in the answer")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return Parsed(None, "not JSON")
    if not isinstance(obj, dict) or set(obj) != {"candidates"}:
        return Parsed(None, "top level must be an object with only 'candidates'")
    items = obj["candidates"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_CANDIDATES:
        return Parsed(None, f"'candidates' must be a list of 1 to {MAX_CANDIDATES}")
    candidates = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"component", "fault_type"}:
            return Parsed(None, "each candidate needs exactly component and fault_type")
        if not all(isinstance(v, str) for v in item.values()):
            return Parsed(None, "component and fault_type must be strings")
        if item["component"] not in candidate_components(topology):
            return Parsed(None, f"invalid candidate: unknown component {item['component']!r}")
        try:
            candidates.append(Candidate(item["component"], item["fault_type"]))
        except ValueError as exc:
            return Parsed(None, f"invalid candidate: {exc}")
    try:
        return Parsed(Diagnosis(tuple(candidates)), None)
    except ValueError as exc:
        return Parsed(None, f"invalid list: {exc}")


@dataclass(frozen=True)
class LLMResult:
    diagnosis: Diagnosis | None
    failure: str | None
    stop_reason: str | None
    usage: Usage
    summary_tokens_estimate: int


def diagnose_llm(
    view: View,
    incident_time: float,
    client: LLMClient,
    guard: BudgetGuard,
    model: str = DEV_MODEL,
    params: SummaryParams | None = None,
    purpose: str = "dev",
) -> LLMResult:
    """One standard-API diagnosis through the budget guard."""
    request = build_request(view, incident_time, model, params)
    est = estimate_tokens(
        request["messages"][0]["content"], (params or SummaryParams()).chars_per_token
    )
    resp = guard.call(client, purpose=purpose, **request)
    parsed = parse_answer(resp.text, resp.stop_reason, view.topology)
    return LLMResult(parsed.diagnosis, parsed.failure, resp.stop_reason, resp.usage, est)


class LLMAnswerError(RuntimeError):
    """The answer did not give a valid diagnosis; the scorer counts it as wrong."""


def make_method(
    client: LLMClient,
    guard: BudgetGuard,
    model: str = DEV_MODEL,
    params: SummaryParams | None = None,
    purpose_prefix: str = "dev",
) -> Callable[[View, float], Diagnosis]:
    """A `diagnose(view, incident_time)` callable for `eval.scoring.diagnose_runs`.
    A failed answer raises, which the scorer records as a wrong diagnosis."""

    def diagnose(view: View, incident_time: float) -> Diagnosis:
        purpose = f"{purpose_prefix}:{view.kind}:{incident_time:.3f}"
        result = diagnose_llm(view, incident_time, client, guard, model, params, purpose)
        if result.diagnosis is None:
            raise LLMAnswerError(result.failure)
        return result.diagnosis

    return diagnose
