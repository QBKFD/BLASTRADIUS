"""Tuning procedure D-167: grid search for the rule baseline and the statistical
method on dev runs, each view separately.

  uv run python -m blastradius.scripts.tune recordings/dev/r_* --out out/tuning/dev-10001

Selection: highest top-1 component accuracy on the fault runs; then fewest false
alarms on the controls; then fewest parameters off default; then grid order.
Per-fault breakdown and a leave-one-run-out estimate are descriptive only.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import itertools
import json
import multiprocessing as mp
import time
from pathlib import Path

from blastradius.eval.scoring import METRICS, Truth, score, truth_from_ground_truth
from blastradius.eval.stats import wilson
from blastradius.rca import rules, statistical
from blastradius.rca.recording import VIEWS, load_ground_truth, load_incident_time, load_view
from blastradius.rca.topology import TOPOLOGIES, V01

CUT_S = 120.0
GRIDS: dict[str, list[tuple[str, tuple]]] = {
    "rules": [
        ("share_rise", (0.1, 0.2, 0.3, 0.5)),
        ("served_ratio_max", (0.1, 0.2, 0.3)),
        ("throttle_rise", (0.05, 0.1, 0.2)),
        ("latency_ratio", (1.5, 2.0, 3.0)),
        ("cpu_ratio", (1.5, 2.0, 3.0)),
    ],
    "statistical": [
        ("z_threshold", (2.0, 2.5, 3.0, 4.0, 5.0)),
        ("bin_s", (5.0, 10.0, 20.0)),
        ("share_sd_floor", (0.01, 0.02, 0.05)),
        ("rel_sd_floor", (0.02, 0.05, 0.1)),
    ],
}
# v0.2 (D-182): the D-167 grid plus the two v0.2 rule thresholds (D-179).
GRIDS_V02: dict[str, list[tuple[str, tuple]]] = {
    "rules": [*GRIDS["rules"], ("block_shift", (0.01, 0.02, 0.05)),
              ("queue_rise", (10.0, 20.0, 50.0))],
    "statistical": GRIDS["statistical"],
}  # fmt: skip
METHODS = {
    "rules": (rules.diagnose, rules.RuleParams),
    "statistical": (statistical.diagnose, statistical.StatParams),
}


def grids(topology: str = V01.name) -> dict:
    return GRIDS if topology == V01.name else GRIDS_V02


def base_params(method: str, topology: str = V01.name):
    """Defaults the grid is applied to: v0.1 RuleParams() (D-171); v0.2 rules
    with the v0.2 defaults (D-179)."""
    if method == "rules":
        return rules.default_params(TOPOLOGIES[topology])
    return statistical.StatParams()


def settings(method: str, topology: str = V01.name) -> list[dict]:
    grid = grids(topology)[method]
    names = [n for n, _ in grid]
    return [dict(zip(names, combo, strict=True)) for combo in itertools.product(
        *(v for _, v in grid))]  # fmt: skip


def off_default(method: str, setting: dict, topology: str = V01.name) -> int:
    defaults = base_params(method, topology)
    return sum(getattr(defaults, k) != v for k, v in setting.items())


def score_run(run_dir: Path, topology: str = V01.name) -> dict:
    """Load one run and score every setting of every method on both views. One run
    at a time keeps memory small (all views at once does not fit in 8 GB). Rule
    features are computed once per view; only the thresholds vary in the grid."""
    truth = truth_from_ground_truth(load_ground_truth(run_dir))
    out = {"run_id": run_dir.name, "truth": truth, "rows": {}}
    if not truth.verified:
        return out
    incident = load_incident_time(run_dir)
    topo = TOPOLOGIES[topology]
    for kind in VIEWS:
        view = load_view(run_dir, kind, cut_s=CUT_S, topology=topo)
        for method in grids(topology):
            base = base_params(method, topology)
            feats = rules.rule_features(view, incident, base) if method == "rules" else None
            rows = []
            for setting in settings(method, topology):
                p = dataclasses.replace(base, **setting)
                try:
                    if method == "rules":
                        d = rules.diagnose_from_features(feats, p, topo)
                    else:
                        d = statistical.diagnose(view, incident, p)
                except Exception:  # counted as wrong (D-149)
                    d = None
                rows.append({**score(d, truth), "error": d is None,
                             "top1": None if d is None else d.components()[0]})  # fmt: skip
            out["rows"][(method, kind)] = rows
    return out


def select(
    method: str, rows: list[list[dict]], truths: list[Truth], keep: list[int],
    topology: str = V01.name,
) -> int:  # fmt: skip
    """Index of the chosen setting using only runs in `keep` (D-167 order)."""
    faults = [i for i in keep if not truths[i].is_control]
    controls = [i for i in keep if truths[i].is_control]
    sets = settings(method, topology)

    def key(j: int):
        acc = sum(rows[j][i]["top1_component"] for i in faults)
        alarms = sum(rows[j][i]["top1"] != "none" for i in controls)
        return (-acc, alarms, off_default(method, sets[j], topology), j)

    return min(range(len(rows)), key=key)


def summary(rows: list[dict], truths: list[Truth]) -> dict:
    faults = [i for i, t in enumerate(truths) if not t.is_control]
    controls = [i for i, t in enumerate(truths) if t.is_control]
    out = {}
    for m in METRICS:
        k = sum(rows[i][m] for i in faults)
        out[m] = dataclasses.asdict(wilson(k, len(faults)))
    per_fault = {}
    for fid in sorted({truths[i].fault_id for i in faults}):
        idx = [i for i in faults if truths[i].fault_id == fid]
        per_fault[fid] = {
            "runs": len(idx),
            "top1_component": sum(rows[i]["top1_component"] for i in idx),
            "top1_pair": sum(rows[i]["top1_pair"] for i in idx),
            "top1_answers": [rows[i]["top1"] for i in idx],
        }
    alarms = sum(rows[i]["top1"] != "none" for i in controls)
    out["per_fault"] = per_fault
    out["false_alarms"] = {"alarms": alarms, "controls": len(controls),
                           "rate": dataclasses.asdict(wilson(alarms, len(controls)))}  # fmt: skip
    out["errors"] = sum(r["error"] for r in rows)
    return out


def search(method: str, kind: str, scored: list[dict], topology: str = V01.name) -> dict:
    """D-167 selection on precomputed per-run results (verified runs only)."""
    sets = settings(method, topology)
    truths = [r["truth"] for r in scored]
    # rows[j][i]: setting j on run i
    rows = [[r["rows"][(method, kind)][j] for r in scored] for j in range(len(sets))]
    every = list(range(len(truths)))
    chosen = select(method, rows, truths, every, topology)
    faults = [i for i in every if not truths[i].is_control]
    best_acc = sum(rows[chosen][i]["top1_component"] for i in faults)
    tied = sum(
        sum(rows[j][i]["top1_component"] for i in faults) == best_acc for j in range(len(sets))
    )
    default_idx = next(
        (j for j, s in enumerate(sets) if off_default(method, s, topology) == 0), None
    )
    loo = []
    for held in every:
        j = select(method, rows, truths, [i for i in every if i != held], topology)
        loo.append(rows[j][held])
    loo_faults = [loo[i]["top1_component"] for i in faults]
    loo_controls = [loo[i]["top1"] != "none" for i in every if truths[i].is_control]
    return {
        "method": method,
        "view": kind,
        "settings_searched": len(sets),
        "chosen": sets[chosen],
        "chosen_off_default": off_default(method, sets[chosen], topology),
        "best_accuracy_runs": best_acc,
        "settings_tied_at_best_accuracy": tied,
        "chosen_scores": summary(rows[chosen], truths),
        "default_in_grid": default_idx is not None,
        "default_scores": None if default_idx is None else summary(rows[default_idx], truths),
        "leave_one_run_out": {
            "top1_component": dataclasses.asdict(wilson(sum(loo_faults), len(loo_faults))),
            "false_alarms": sum(loo_controls),
            "controls": len(loo_controls),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.tune")
    parser.add_argument("run_dirs", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--topology", default=V01.name, choices=sorted(TOPOLOGIES))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    scored_all = []
    with mp.get_context("spawn").Pool(args.workers) as pool:
        job = functools.partial(score_run, topology=args.topology)
        for i, res in enumerate(pool.imap(job, sorted(args.run_dirs)), 1):
            scored_all.append(res)
            elapsed = round(time.perf_counter() - t0, 1)
            print(json.dumps({"scored_run": i, "run_id": res["run_id"], "seconds": elapsed}),
                  flush=True)  # fmt: skip
    scored = [r for r in scored_all if r["truth"].verified]
    results = {
        "procedure": "D-167" if args.topology == V01.name else "D-167 with the D-182 grid",
        "topology": args.topology,
        "cut_s": CUT_S,
        "runs": [r["run_id"] for r in scored],
        "fault_runs": sum(not r["truth"].is_control for r in scored),
        "control_runs": sum(r["truth"].is_control for r in scored),
        "excluded_unverified": [r["run_id"] for r in scored_all if not r["truth"].verified],
        "searches": [
            search(m, k, scored, args.topology) for m in grids(args.topology) for k in VIEWS
        ],
        "seconds": round(time.perf_counter() - t0, 1),
    }
    (args.out / "tuning.json").write_text(json.dumps(results, indent=1, default=str) + "\n")
    for res in results["searches"]:
        print(json.dumps({k: res[k] for k in ("method", "view", "chosen")}), flush=True)


if __name__ == "__main__":
    main()
