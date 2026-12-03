"""Test-set evaluation (PLAN.md stage 4; D-172, D-173).

  uv run python -m blastradius.scripts.evaluate subset recordings/test --out out/test
  uv run python -m blastradius.scripts.evaluate free recordings/test --out out/test
  uv run python -m blastradius.scripts.evaluate llm recordings/test --out out/test \\
      --cap 3.0 --env PATH_TO_ENV
  uv run python -m blastradius.scripts.evaluate report recordings/test --out out/test

Every diagnosis is written to its own file under --out. A file that exists is never
recomputed, so an LLM call is never made twice for the same run, view, cut and
sample (D-061). `report` rebuilds results.json and results.md from those files and
the recordings' ground truth only.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import math
import random
import statistics
import time
from collections import defaultdict
from pathlib import Path

from blastradius.eval.scoring import (
    DiagnosisRecord,
    Truth,
    evaluate,
    score,
    to_markdown,
    truth_from_ground_truth,
)
from blastradius.eval.stats import wilson
from blastradius.rca import llm_method, random_baseline, rules, statistical
from blastradius.rca.recording import (
    APP_ONLY,
    FULL,
    VIEWS,
    load_ground_truth,
    load_incident_time,
    load_view,
    load_vmstat,
)
from blastradius.rca.types import NONE, Candidate, Diagnosis

CUTS = (15.0, 30.0, 60.0, 120.0)
MAIN_CUT = 120.0
FREE_METHODS = {
    "rules": rules.diagnose,
    "statistical": statistical.diagnose,
    "random": random_baseline.diagnose,
}
BASELINE = "rules"
FAMILY = ("statistical", "llm_haiku")  # D-173
VARIANT = llm_method.V2  # D-169, D-171
MODELS = {"llm_haiku": "claude-haiku-5-5", "llm_opus": "claude-opus-5-5"}
SUBSET_SEED = "subset:20001"
SUBSET_COUNTS = {"fault": 8, "control": 12}  # PLAN.md budget section


@dataclasses.dataclass(frozen=True)
class Job:
    method: str
    view: str
    cut_s: float
    sample: int
    subset_only: bool


# PLAN.md order of LLM jobs: Haiku sample 1 on all runs, Opus subset, Haiku extras.
JOBS = (
    Job("llm_haiku", FULL, MAIN_CUT, 1, False),
    Job("llm_haiku", APP_ONLY, MAIN_CUT, 1, False),
    Job("llm_opus", FULL, MAIN_CUT, 1, True),
    Job("llm_haiku", FULL, MAIN_CUT, 2, True),
    Job("llm_haiku", FULL, MAIN_CUT, 3, True),
    Job("llm_haiku", FULL, 15.0, 1, True),
    Job("llm_haiku", FULL, 30.0, 1, True),
    Job("llm_haiku", FULL, 60.0, 1, True),
)


def run_dirs(root: Path) -> list[Path]:
    return sorted(p for p in Path(root).glob("r_*") if p.is_dir())


def load_truths(dirs: list[Path]) -> dict[str, Truth]:
    return {d.name: truth_from_ground_truth(load_ground_truth(d)) for d in dirs}


# Subset


def draw_subset(
    truths: dict[str, Truth], seed: str = SUBSET_SEED, counts: dict | None = None
) -> list[str]:
    """Seeded, stratified: 8 runs per fault and 12 controls (PLAN.md), drawn from the
    verified runs sorted by run id. Depends only on run ids and fault ids."""
    counts = counts or SUBSET_COUNTS
    rng = random.Random(seed)
    by_class: dict[str, list[str]] = defaultdict(list)
    for rid, t in sorted(truths.items()):
        if t.verified:
            by_class[t.fault_id].append(rid)
    chosen = []
    for fid in sorted(by_class):
        k = counts["control" if fid == NONE else "fault"]
        if len(by_class[fid]) < k:
            raise ValueError(f"{fid}: {len(by_class[fid])} runs, subset needs {k}")
        chosen += rng.sample(by_class[fid], k)
    return sorted(chosen)


# Records on disk


def _cands(d: Diagnosis | None) -> list | None:
    return None if d is None else [[c.component, c.fault_type] for c in d.candidates]


def _diag(cands: list | None) -> Diagnosis | None:
    return None if cands is None else Diagnosis(tuple(Candidate(c, t) for c, t in cands))


def free_run(run_dir: Path) -> list[dict]:
    """Every free method on one run: both views, every cut."""
    incident = load_incident_time(run_dir)
    out = []
    for cut in CUTS:
        for kind in VIEWS:
            view = load_view(run_dir, kind, cut_s=cut)
            for name, fn in FREE_METHODS.items():
                t0 = time.perf_counter()
                try:
                    d, err = fn(view, incident), None
                except Exception as exc:  # counted as wrong (D-149)
                    d, err = None, f"{type(exc).__name__}: {exc}"
                out.append(
                    {
                        "run_id": run_dir.name,
                        "method": name,
                        "view": kind,
                        "cut_s": cut,
                        "sample": 1,
                        "candidates": _cands(d),
                        "compute_s": time.perf_counter() - t0,
                        "error": err,
                    }
                )
    return out


def job_dir(out: Path, job: Job) -> Path:
    return out / "llm" / job.method / f"{job.view}-{int(job.cut_s)}-s{job.sample}"


def llm_record(run_dir: Path, job: Job, client, guard) -> dict:
    from blastradius.llm.budget import BudgetError
    from blastradius.scripts.llm_dev import run_one

    model = MODELS[job.method]
    build = functools.partial(llm_method.build_request, variant=VARIANT)
    purpose = f"test:{job.method}:{job.view}:{int(job.cut_s)}:s{job.sample}:{run_dir.name}"
    base = {
        "run_id": run_dir.name,
        "method": job.method,
        "view": job.view,
        "cut_s": job.cut_s,
        "sample": job.sample,
        "model": model,
        "variant": VARIANT,
        "purpose": purpose,
    }
    try:
        rec = run_one(run_dir, job.view, model, client, guard, purpose, build, job.cut_s)
    except BudgetError:
        raise  # the guard refused: stop the job, nothing was called
    except Exception as exc:  # API error: counted as wrong, not re-run (D-149)
        return {
            **base,
            "candidates": None,
            "error": f"{type(exc).__name__}: {exc}",
            "parse_failure": None,
            "stop_reason": None,
            "input_tokens": None,
            "output_tokens": None,
            "thinking_tokens": None,
            "compute_s": None,
            "cost_eur": None,
        }
    rec.update(base)
    rec["error"] = None
    rec["compute_s"] = rec.pop("seconds")
    rec["cost_eur"] = guard.prices.cost_eur(
        model, "standard", rec["input_tokens"], rec["output_tokens"]
    )
    return rec


def load_records(out: Path) -> list[dict]:
    recs = []
    for path in sorted((out / "free").glob("*.json")):
        recs += json.loads(path.read_text())
    for path in sorted((out / "llm").glob("*/*/*.json")):
        recs.append(json.loads(path.read_text()))
    return recs


def to_diag_record(r: dict) -> DiagnosisRecord:
    return DiagnosisRecord(
        r["run_id"],
        r["method"],
        r["view"],
        r["cut_s"],
        _diag(r["candidates"]),
        r["compute_s"] or 0.0,
        r.get("error") or r.get("parse_failure"),
    )


# Report pieces


def select(recs: list[dict], cut: float, sample: int = 1, runs: set[str] | None = None):
    return [
        r
        for r in recs
        if r["cut_s"] == cut and r["sample"] == sample and (runs is None or r["run_id"] in runs)
    ]


def cuts_table(recs: list[dict], truths: dict[str, Truth], runs: set[str]) -> dict:
    """Top-1 component on fault runs and false alarms on controls, per method, view
    and cut, over `runs`. Sample 1 only. Descriptive."""
    out: dict = {}
    cells: dict = defaultdict(dict)
    for r in recs:
        if r["sample"] == 1 and r["run_id"] in runs:
            cells[(r["method"], r["view"], r["cut_s"])][r["run_id"]] = r
    for (method, view, cut), by_run in sorted(cells.items()):
        faults = [rid for rid in by_run if not truths[rid].is_control]
        ctrls = [rid for rid in by_run if truths[rid].is_control]
        ok = sum(score(_diag(by_run[r]["candidates"]), truths[r])["top1_component"] for r in faults)
        alarms = sum(
            by_run[r]["candidates"] is None or by_run[r]["candidates"][0][0] != NONE for r in ctrls
        )
        out.setdefault(method, {}).setdefault(view, {})[str(int(cut))] = {
            "top1_component": dataclasses.asdict(wilson(ok, len(faults))),
            "false_alarm": dataclasses.asdict(wilson(alarms, len(ctrls))),
        }
    return out


def time_to_diagnosis(
    recs: list[dict], truths: dict[str, Truth], runs: set[str], view: str = FULL
) -> dict:
    """PLAN.md: per fault run, the smallest cut with a correct top-1 component plus
    the compute time at that cut; runs never correct count as "> 120 s". Median per
    method over the fault runs in `runs`, only for methods scored at every cut."""
    by: dict = defaultdict(lambda: defaultdict(dict))
    for r in recs:
        if r["sample"] == 1 and r["view"] == view and r["run_id"] in runs:
            by[r["method"]][r["run_id"]][r["cut_s"]] = r
    out = {}
    for method, per_run in sorted(by.items()):
        fault_runs = [rid for rid in per_run if not truths[rid].is_control]
        if not fault_runs or any(set(per_run[rid]) != set(CUTS) for rid in fault_runs):
            continue
        values = []
        for rid in fault_runs:
            t = math.inf
            for cut in CUTS:
                r = per_run[rid][cut]
                if score(_diag(r["candidates"]), truths[rid])["top1_component"]:
                    t = cut + (r["compute_s"] or 0.0)
                    break
            values.append(t)
        med = statistics.median(values)
        out[method] = {
            "fault_runs": len(values),
            "never_correct": sum(math.isinf(v) for v in values),
            "median_s": None if math.isinf(med) else round(med, 2),
            "median_label": "> 120 s" if math.isinf(med) else f"{med:.1f} s",
        }
    return out


def llm_costs(recs: list[dict], truths: dict[str, Truth]) -> dict:
    groups: dict = defaultdict(list)
    for r in recs:
        if r["method"].startswith("llm_"):
            groups[(r["method"], r["view"], int(r["cut_s"]), r["sample"])].append(r)
    out = {}
    for (method, view, cut, sample), rows in sorted(groups.items()):
        costs = [r["cost_eur"] for r in rows if r["cost_eur"] is not None]
        correct = 0
        for r in rows:
            t, d = truths[r["run_id"]], _diag(r["candidates"])
            if t.is_control:
                correct += d is not None and d.top.component == NONE
            else:
                correct += score(d, t)["top1_component"]
        stops: dict = defaultdict(int)
        for r in rows:
            stops[str(r["stop_reason"])] += 1
        ins = [r["input_tokens"] for r in rows if r["input_tokens"] is not None]
        outs = [r["output_tokens"] for r in rows if r["output_tokens"] is not None]
        secs = [r["compute_s"] for r in rows if r["compute_s"] is not None]
        total = sum(costs)
        out[f"{method}/{view}/{cut}/s{sample}"] = {
            "model": MODELS[method],
            "calls": len(rows),
            "api_errors": sum(r["error"] is not None for r in rows),
            "parse_failures": sum(r.get("parse_failure") is not None for r in rows),
            "stop_reasons": dict(stops),
            "input_tokens_mean": statistics.mean(ins) if ins else None,
            "output_tokens_mean": statistics.mean(outs) if outs else None,
            "output_tokens_max": max(outs, default=None),
            "thinking_tokens_total": sum(r.get("thinking_tokens") or 0 for r in rows),
            "cost_eur_total": total,
            "cost_eur_mean": statistics.mean(costs) if costs else None,
            "cost_eur_median": statistics.median(costs) if costs else None,
            "correct": correct,
            "cost_eur_per_correct": total / correct if correct else None,
            "seconds_median": statistics.median(secs) if secs else None,
        }
    return out


def agreement(recs: list[dict], runs: set[str]) -> dict:
    """Haiku, full view, 120 s, samples 1 to 3 on the subset: how often the top-1
    component agrees (PLAN.md: samples 2 and 3 are used only for this)."""
    tops: dict = defaultdict(dict)
    for r in recs:
        if (
            r["method"] == "llm_haiku"
            and r["view"] == FULL
            and r["cut_s"] == MAIN_CUT
            and r["run_id"] in runs
        ):
            c = r["candidates"]
            tops[r["run_id"]][r["sample"]] = None if c is None else c[0][0]
    full = [t for t in tops.values() if set(t) == {1, 2, 3}]
    if not full:
        return {"runs": 0}
    pairs = [(1, 2), (1, 3), (2, 3)]
    return {
        "runs": len(full),
        "all_three_agree": sum(t[1] == t[2] == t[3] for t in full),
        "pairwise_agree": {f"{a}-{b}": sum(t[a] == t[b] for t in full) for a, b in pairs},
    }


def steal_summary(dirs: list[Path], truths: dict[str, Truth]) -> dict:
    """Host CPU steal per run over the scored fault window (D-028, D-160). No
    exclusion threshold was fixed before the fault runs (D-173), so this is reported
    as a distribution only."""
    means, maxes = [], []
    for d in dirs:
        t = truths[d.name]
        rows = load_vmstat(d / "host_vmstat.csv")
        if t.fault_window_start is not None and t.fault_window_end is not None:
            rows = [r for r in rows if t.fault_window_start <= r.ts <= t.fault_window_end]
        if not rows:
            continue
        st = [r.steal for r in rows]
        means.append(statistics.mean(st))
        maxes.append(max(st))
    return {
        "runs": len(means),
        "mean_of_means_pct": statistics.mean(means) if means else None,
        "max_of_means_pct": max(means, default=None),
        "max_pct": max(maxes, default=None),
        "runs_with_any_steal": sum(m > 0 for m in maxes),
    }


def _p(p: dict) -> str:
    return (
        "n/a"
        if p["p"] is None
        else f"{p['p']:.2f} [{p['lo']:.2f}, {p['hi']:.2f}] ({p['k']}/{p['n']})"
    )


def extra_markdown(res: dict) -> str:
    lines = [
        "",
        "## Test set",
        "",
        f"{res['test_set']['runs']} runs (D-172): "
        + ", ".join(f"{k} {v}" for k, v in res["test_set"]["per_class"].items())
        + ".",
        "Classes are unequal; pooled numbers weight F4 and F5 less.",
        "",
    ]
    lines += [
        "## LLM subset, all methods on the same runs (120 s, sample 1, descriptive)",
        "",
        f"Subset: {len(res['subset'])} runs, 8 per fault plus 12 controls (seed {SUBSET_SEED}).",
        "",
    ]
    sub = res["subset_eval"]
    lines += [
        "| Method | View | top-1 component | top-1 pair | false alarm |",
        "|---|---|---|---|---|",
    ]
    for m, views in sorted(sub["methods"].items()):
        for v, x in sorted(views.items()):
            lines.append(
                f"| {m} | {v} | {_p(x['fault_runs']['top1_component'])} | "
                f"{_p(x['fault_runs']['top1_pair'])} | "
                f"{_p(x['controls']['false_alarm'])} |"
            )
    for title, key in (("all runs", "cuts_all"), ("LLM subset", "cuts_subset")):
        lines += [
            "",
            f"## Evidence window, {title}: top-1 component on fault runs",
            "",
            "| Method | View | 15 s | 30 s | 60 s | 120 s |",
            "|---|---|---|---|---|---|",
        ]
        for m, views in sorted(res[key].items()):
            for v, cuts in sorted(views.items()):
                cells = [
                    _p(cuts[c]["top1_component"]) if c in cuts else ""
                    for c in ("15", "30", "60", "120")
                ]
                lines.append(f"| {m} | {v} | " + " | ".join(cells) + " |")
    for title, key in (("all runs", "ttd_all"), ("LLM subset", "ttd_subset")):
        lines += [
            "",
            f"## Time to diagnosis, full view, {title}",
            "",
            "| Method | fault runs | never correct by 120 s | median |",
            "|---|---|---|---|",
        ]
        for m, x in sorted(res[key].items()):
            lines.append(
                f"| {m} | {x['fault_runs']} | {x['never_correct']} | {x['median_label']} |"
            )
    lines += [
        "",
        "## LLM calls and cost (standard API, list prices read on "
        f"{res['prices_read_on']}, EUR with the guard's margin)",
        "",
        "| Job | calls | API errors | parse failures | input mean | output mean | "
        "total EUR | EUR per correct |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for job, x in res["llm_costs"].items():
        per = "n/a" if x["cost_eur_per_correct"] is None else f"{x['cost_eur_per_correct']:.4f}"
        lines.append(
            f"| {job} | {x['calls']} | {x['api_errors']} | {x['parse_failures']} | "
            f"{x['input_tokens_mean'] or 0:.0f} | {x['output_tokens_mean'] or 0:.0f} | "
            f"{x['cost_eur_total']:.4f} | {per} |"
        )
    ag = res["agreement"]
    if ag.get("runs"):
        lines += [
            "",
            "## LLM run-to-run agreement (Haiku, full view, 120 s, subset)",
            "",
            f"Top-1 component equal in all 3 samples: {ag['all_three_agree']} of "
            f"{ag['runs']} runs. Pairwise: "
            + ", ".join(f"{k} {v}" for k, v in ag["pairwise_agree"].items())
            + ".",
        ]
    st = res["steal"]
    lines += [
        "",
        "## Host CPU steal during the fault window",
        "",
        f"{st['runs']} runs; mean of per-run means {st['mean_of_means_pct']:.3f}%, "
        f"largest per-run mean {st['max_of_means_pct']:.3f}%, largest sample "
        f"{st['max_pct']:.1f}%, runs with any steal {st['runs_with_any_steal']}. No "
        "exclusion threshold was fixed before the fault runs (D-173), so no runs are "
        "excluded.",
    ]
    return "\n".join(lines) + "\n"


def report(root: Path, out: Path, prices_path: Path) -> dict:
    import yaml

    dirs = run_dirs(root)
    truths = load_truths(dirs)
    subset = set(json.loads((out / "subset.json").read_text())["runs"])
    recs = load_records(out)
    main_recs = [to_diag_record(r) for r in select(recs, MAIN_CUT)]
    present = {r.method for r in main_recs}
    family = [m for m in FAMILY if m in present]
    main = evaluate(main_recs, list(truths.values()), BASELINE, family)
    sub_truths = [t for rid, t in truths.items() if rid in subset]
    sub = evaluate(
        [to_diag_record(r) for r in select(recs, MAIN_CUT, runs=subset)],
        sub_truths,
        BASELINE,
        family=[],
    )
    per_class: dict = defaultdict(int)
    for t in truths.values():
        per_class[t.fault_id] += 1
    res = {
        "test_set": {"runs": len(truths), "per_class": dict(sorted(per_class.items()))},
        "family": family,
        "variant": VARIANT,
        "prompt_sha256": llm_method.prompt_sha256(VARIANT),
        "prices_read_on": yaml.safe_load(prices_path.read_text())["read_on"],
        "main": main,
        "subset": sorted(subset),
        "subset_eval": sub,
        "cuts_all": cuts_table(
            [r for r in recs if r["method"] in FREE_METHODS], truths, set(truths)
        ),
        "cuts_subset": cuts_table(recs, truths, subset),
        "ttd_all": time_to_diagnosis(recs, truths, set(truths)),
        "ttd_subset": time_to_diagnosis(recs, truths, subset),
        "llm_costs": llm_costs(recs, truths),
        "agreement": agreement(recs, subset),
        "steal": steal_summary(dirs, truths),
    }
    (out / "results.json").write_text(json.dumps(res, indent=1, default=str))
    (out / "results.md").write_text(to_markdown(main) + extra_markdown(res))
    return res


# Commands


def cmd_subset(args) -> None:
    truths = load_truths(run_dirs(args.root))
    runs = draw_subset(truths)
    per = defaultdict(int)
    for r in runs:
        per[truths[r].fault_id] += 1
    (args.out / "subset.json").write_text(
        json.dumps(
            {"seed": SUBSET_SEED, "counts": dict(sorted(per.items())), "runs": runs}, indent=1
        )
    )
    print(json.dumps({"runs": len(runs), "counts": dict(sorted(per.items()))}))


def cmd_free(args) -> None:
    (args.out / "free").mkdir(parents=True, exist_ok=True)
    for d in run_dirs(args.root):
        path = args.out / "free" / f"{d.name}.json"
        if not path.exists():
            path.write_text(json.dumps(free_run(d)))
    print(json.dumps({"runs": len(list((args.out / "free").glob("*.json")))}))


def cmd_llm(args, client=None) -> None:
    from blastradius.scripts.llm_dev import make_guard, real_client

    guard = make_guard(args.cap, args.ledger, args.prices)
    client = client or real_client(args.env)
    truths = load_truths(run_dirs(args.root))
    subset = set(json.loads((args.out / "subset.json").read_text())["runs"])
    jobs = [j for j in JOBS if args.jobs is None or j.method in args.jobs]
    for job in jobs:
        jdir = job_dir(args.out, job)
        jdir.mkdir(parents=True, exist_ok=True)
        for d in run_dirs(args.root):
            if not truths[d.name].verified or (job.subset_only and d.name not in subset):
                continue
            path = jdir / f"{d.name}.json"
            if path.exists():  # never call twice for the same job and run
                continue
            path.write_text(json.dumps(llm_record(d, job, client, guard), indent=1))
        print(
            json.dumps(
                {
                    "job": str(jdir.relative_to(args.out)),
                    "files": len(list(jdir.glob("*.json"))),
                    "ledger_eur": round(guard.state().settled_eur, 4),
                }
            ),
            flush=True,
        )


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="blastradius.scripts.evaluate")
    p.add_argument("command", choices=("subset", "free", "llm", "report"))
    p.add_argument("root", type=Path, help="recordings/test")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cap", type=float, default=10.0)  # D-175
    p.add_argument("--jobs", nargs="*", default=None, help="llm_haiku and/or llm_opus")
    p.add_argument("--ledger", type=Path, default=Path("llm_spend/ledger.jsonl"))
    p.add_argument("--prices", type=Path, default=Path("llm_spend/prices.yaml"))
    p.add_argument("--env", type=Path, default=Path(".env"))
    args = p.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.command == "report":
        res = report(args.root, args.out, args.prices)
        print(json.dumps({"family": res["family"], "written": str(args.out / "results.md")}))
    else:
        {"subset": cmd_subset, "free": cmd_free, "llm": cmd_llm}[args.command](args)


if __name__ == "__main__":
    main()
