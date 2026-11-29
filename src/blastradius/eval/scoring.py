"""Scorer (PLAN.md "Planned metrics" and "Preregistered primary comparison"; D-148,
D-149).

- Primary: top-1 component accuracy on fault runs, Wilson 95% CI.
- Secondary: top-3 component, top-1 and top-3 (component, fault type) pair.
- Controls: a run is correct if top-1 is "none"; false alarm rate = share of
  control runs whose top-1 is not "none".
- Per-fault tables, both views, descriptive.
- Primary comparison: full view, fault runs pooled, exact McNemar of each method in
  the family against the rule baseline, Holm correction, paired bootstrap CI of
  the accuracy difference.

Runs with `injection_verified` false are excluded and counted (FAULTS.md). A
diagnosis that failed (the method raised, or for an LLM did not parse) counts as
wrong on every metric and is counted per method.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from blastradius.eval.stats import holm, mcnemar_exact, paired_bootstrap_diff, wilson
from blastradius.rca.recording import (
    APP_ONLY,
    DEFAULT_CUT_S,
    FULL,
    load_ground_truth,
    load_incident_time,
    load_view,
)
from blastradius.rca.types import NONE, Diagnosis

METRICS = ("top1_component", "top3_component", "top1_pair", "top3_pair")
PRIMARY_METRIC = "top1_component"
PRIMARY_VIEW = FULL
BASELINE = "rules"
DESCRIPTIVE_ONLY = frozenset({"random"})
N_COMPONENTS = 5  # gateway, checker, mock_llm, redis, none
N_PAIRS = 33  # 4 components x 8 fault types + none (PLAN.md)
RANDOM_BASELINES = {
    "top1_component": 1 / N_COMPONENTS,
    "top3_component": 3 / N_COMPONENTS,
    "top1_pair": 1 / N_PAIRS,
    "top3_pair": 3 / N_PAIRS,
}
CONTROL = "none"


@dataclass(frozen=True)
class Truth:
    run_id: str
    fault_id: str  # "none" for a control
    component: str
    fault_type: str
    verified: bool
    # Scored fault window (D-160): from the injector issuing the command to the
    # injector issuing the revert. The confirmation time is kept beside it; the
    # 120 s hold counts from the confirmation. None when the record lacks a time.
    fault_window_start: float | None = None
    fault_window_end: float | None = None
    inject_confirmed: float | None = None

    @property
    def is_control(self) -> bool:
        return self.fault_id == CONTROL


def _iso(value: str | None) -> float | None:
    from blastradius.rca.recording import parse_utc

    return None if not value else parse_utc(value)


def truth_from_ground_truth(gt: dict) -> Truth:
    return Truth(
        run_id=gt["run_id"],
        fault_id=gt["fault_id"],
        component=gt["component"],
        fault_type=gt["fault_type"],
        verified=bool(gt["injection_verified"]),
        fault_window_start=_iso(gt.get("inject_issued_at")),
        fault_window_end=_iso(gt.get("revert_issued_at")),
        inject_confirmed=_iso(gt.get("inject_confirmed_at")),
    )


@dataclass(frozen=True)
class DiagnosisRecord:
    run_id: str
    method: str
    view: str
    cut_s: float | None
    diagnosis: Diagnosis | None  # None: the method failed on this run
    compute_s: float
    error: str | None = None


def score(d: Diagnosis | None, t: Truth) -> dict[str, bool]:
    """Correctness of one diagnosis on each metric. For a control the truth is
    (none, none)."""
    if d is None:
        return dict.fromkeys(METRICS, False)
    pair = (t.component, t.fault_type)
    comps = d.components()
    pairs = [(c.component, c.fault_type) for c in d.candidates]
    return {
        "top1_component": comps[0] == t.component,
        "top3_component": t.component in comps[:3],
        "top1_pair": pairs[0] == pair,
        "top3_pair": pair in pairs[:3],
    }


def diagnose_runs(
    run_dirs: Iterable[Path],
    methods: dict[str, Callable],
    views: Sequence[str] = (FULL, APP_ONLY),
    cut_s: float | None = DEFAULT_CUT_S,
    clock: Callable[[], float] | None = None,
) -> tuple[list[DiagnosisRecord], list[Truth]]:
    """Run every method on every run and view. Methods get only the view and the
    incident time; ground truth is read separately for scoring."""
    import time

    clock = clock or time.perf_counter
    records: list[DiagnosisRecord] = []
    truths: list[Truth] = []
    for run_dir in run_dirs:
        run_dir = Path(run_dir)
        incident = load_incident_time(run_dir)
        run_id = run_dir.name
        for kind in views:
            view = load_view(run_dir, kind, cut_s=cut_s)
            for name, fn in methods.items():
                t0 = clock()
                try:
                    d, err = fn(view, incident), None
                except Exception as exc:  # counted as a wrong diagnosis (D-149)
                    d, err = None, f"{type(exc).__name__}: {exc}"
                records.append(DiagnosisRecord(run_id, name, kind, cut_s, d, clock() - t0, err))
        truths.append(truth_from_ground_truth(load_ground_truth(run_dir)))
    return records, truths


def _prop(flags: list[bool]) -> dict:
    return asdict(wilson(sum(flags), len(flags)))


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, math.ceil(q * len(s)) - 1)]


def evaluate(
    records: Sequence[DiagnosisRecord],
    truths: Sequence[Truth],
    baseline: str = BASELINE,
    family: Sequence[str] | None = None,
    alpha: float = 0.05,
    bootstrap_resamples: int = 10_000,
    bootstrap_seed: int = 0,
) -> dict:
    by_run = {t.run_id: t for t in truths}
    if len(by_run) != len(truths):
        raise ValueError("duplicate run ids in truths")
    excluded = sorted(t.run_id for t in truths if not t.verified)
    kept = {r: t for r, t in by_run.items() if t.verified}
    cell: dict[tuple[str, str], dict[str, tuple]] = defaultdict(dict)
    for rec in records:
        if rec.run_id not in by_run:
            raise ValueError(f"diagnosis for unknown run {rec.run_id}")
        if rec.run_id not in kept:
            continue
        key = (rec.method, rec.view)
        if rec.run_id in cell[key]:
            raise ValueError(f"two diagnoses for {key} on {rec.run_id}")
        cell[key][rec.run_id] = (score(rec.diagnosis, kept[rec.run_id]), rec)
    fault_ids = sorted({t.fault_id for t in kept.values() if not t.is_control})
    fault_runs = sorted(r for r, t in kept.items() if not t.is_control)
    control_runs = sorted(r for r, t in kept.items() if t.is_control)

    methods: dict[str, dict] = defaultdict(dict)
    for (method, view), runs in sorted(cell.items()):
        missing = sorted(set(kept) - set(runs))
        faults = [runs[r][0] for r in fault_runs if r in runs]
        per_fault = {}
        for fid in fault_ids:
            rows = [runs[r][0] for r in fault_runs if r in runs and kept[r].fault_id == fid]
            per_fault[fid] = {m: _prop([x[m] for x in rows]) for m in METRICS}
        controls = [runs[r] for r in control_runs if r in runs]
        none_top = [
            rec.diagnosis is not None and rec.diagnosis.top.component == NONE for _, rec in controls
        ]
        times = [rec.compute_s for _, rec in runs.values()]
        methods[method][view] = {
            "fault_runs": {m: _prop([x[m] for x in faults]) for m in METRICS},
            "per_fault": per_fault,
            "controls": {
                "top1_none": _prop(none_top),
                "false_alarm": _prop([not x for x in none_top]),
            },
            "failed": sum(1 for _, rec in runs.values() if rec.diagnosis is None),
            "missing_runs": missing,
            "compute_s": {
                "median": statistics.median(times) if times else None,
                "p95": _quantile(times, 0.95),
            },
        }

    names = sorted({m for m, _ in cell})
    if family is None:
        family = [m for m in names if m != baseline and m not in DESCRIPTIVE_ONLY]
    primary = _primary(
        cell, fault_runs, baseline, list(family), alpha, bootstrap_resamples, bootstrap_seed
    )
    return {
        "random_baselines": RANDOM_BASELINES,
        "n_runs": {"fault": len(fault_runs), "control": len(control_runs)},
        "excluded_unverified": excluded,
        "methods": dict(methods),
        "primary": primary,
    }


def _primary(cell, fault_runs, baseline, family, alpha, resamples, seed) -> dict:
    base = cell.get((baseline, PRIMARY_VIEW), {})
    if family and any(r not in base for r in fault_runs):
        raise ValueError("the baseline must be scored on every fault run (full view)")
    base_flags = [base[r][0][PRIMARY_METRIC] for r in fault_runs]
    tests, pvals = {}, {}
    for m in family:
        runs = cell.get((m, PRIMARY_VIEW), {})
        missing = [r for r in fault_runs if r not in runs]
        if missing:
            raise ValueError(f"family method {m} is missing {len(missing)} fault runs")
        flags = [runs[r][0][PRIMARY_METRIC] for r in fault_runs]
        mc = mcnemar_exact(flags, base_flags)
        boot = paired_bootstrap_diff(flags, base_flags, resamples, seed)
        tests[m] = {"n": len(flags), "b": mc.b, "c": mc.c, "p": mc.p_value, **boot}
        pvals[m] = mc.p_value
    for m, h in holm(pvals, alpha).items():
        tests[m].update(p_holm=h["p_holm"], reject=h["reject"])
    return {
        "view": PRIMARY_VIEW,
        "metric": PRIMARY_METRIC,
        "baseline": baseline,
        "family": list(family),
        "alpha": alpha,
        "tests": tests,
    }


# Markdown tables


def _fmt(p: dict) -> str:
    if p["p"] is None:
        return f"n/a (n={p['n']})"
    return f"{p['p']:.2f} [{p['lo']:.2f}, {p['hi']:.2f}] (n={p['n']})"


def to_markdown(results: dict) -> str:
    rb = results["random_baselines"]
    lines = [
        "# Results",
        "",
        f"Fault runs: {results['n_runs']['fault']}. Control runs: "
        f"{results['n_runs']['control']}. Excluded (injection not verified): "
        f"{len(results['excluded_unverified'])}.",
        "",
        "Accuracy with Wilson 95% CI and n. Random-guess baselines: "
        + ", ".join(f"{m} {v:.3f}" for m, v in rb.items())
        + ".",
        "",
    ]
    for view in (FULL, APP_ONLY):
        lines += [f"## {view} view, fault runs pooled", ""]
        lines += ["| Method | " + " | ".join(METRICS) + " | false alarm (controls) |"]
        lines += ["|" + "---|" * (len(METRICS) + 2)]
        for method, views in sorted(results["methods"].items()):
            if view not in views:
                continue
            v = views[view]
            row = [_fmt(v["fault_runs"][m]) for m in METRICS]
            lines.append(
                f"| {method} | " + " | ".join(row) + f" | {_fmt(v['controls']['false_alarm'])} |"
            )
        lines += ["| random guess | " + " | ".join(f"{rb[m]:.3f}" for m in METRICS) + " | |", ""]
        lines += [f"### {view} view, top-1 component per fault (descriptive)", ""]
        fids = sorted(
            {f for vs in results["methods"].values() if view in vs for f in vs[view]["per_fault"]}
        )
        lines += ["| Method | " + " | ".join(fids) + " |", "|" + "---|" * (len(fids) + 1)]
        for method, views in sorted(results["methods"].items()):
            if view in views:
                pf = views[view]["per_fault"]
                lines.append(
                    f"| {method} | "
                    + " | ".join(_fmt(pf[f]["top1_component"]) for f in fids)
                    + " |"
                )
        lines.append("")
    pr = results["primary"]
    lines += [
        "## Primary comparison",
        "",
        f"{pr['metric']}, {pr['view']} view, fault runs pooled; exact McNemar against "
        f"{pr['baseline']}, Holm over {len(pr['family'])} methods, alpha {pr['alpha']}.",
        "",
        "| Method | n | b | c | p | p (Holm) | reject | diff [95% CI] |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for m, t in sorted(pr["tests"].items()):
        lines.append(
            f"| {m} | {t['n']} | {t['b']} | {t['c']} | {t['p']:.4f} | {t['p_holm']:.4f} | "
            f"{'yes' if t['reject'] else 'no'} | "
            f"{t['diff']:+.3f} [{t['lo']:+.3f}, {t['hi']:+.3f}] |"
        )
    return "\n".join(lines) + "\n"
