"""v0.2 test-set evaluation (V02_DESIGN.md step 4; D-190, D-191). evaluate.py stays
the v0.1 driver unchanged.

  uv run python -m blastradius.scripts.evaluate_v02 subset recordings/v02/test --out OUT
  uv run python -m blastradius.scripts.evaluate_v02 free recordings/v02/test --out OUT
  uv run python -m blastradius.scripts.evaluate_v02 llm recordings/v02/test --out OUT --cap 10
  uv run python -m blastradius.scripts.evaluate_v02 opus recordings/v02/test --out OUT --cap 10
  uv run python -m blastradius.scripts.evaluate_v02 report recordings/v02/test --out OUT

Frozen settings (D-190): rules V02_FROZEN_RULE_PARAMS, statistical
V02_FROZEN_STAT_PARAMS per view, LLM V2 on topology v0.2. Every diagnosis is a
file under OUT; a file that exists is never recomputed, so no LLM call is made
twice for the same run, view, cut and sample (D-061). Opus runs through the
Message Batches API (D-175). `report` reads only those files and the ground truth.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import random
import time
from collections import defaultdict
from pathlib import Path

from blastradius.eval.scoring import evaluate, score, to_markdown
from blastradius.eval.stats import holm, mcnemar_exact, paired_bootstrap_diff, wilson
from blastradius.rca import llm_method, random_baseline, rules, statistical
from blastradius.rca.recording import (
    APP_ONLY,
    FULL,
    VIEWS,
    load_ground_truth,
    load_incident_time,
    load_view,
)
from blastradius.rca.topology import V02
from blastradius.rca.types import FAULT_TYPES, NONE
from blastradius.scripts.evaluate import (
    CUTS,
    MAIN_CUT,
    Job,
    _cands,
    agreement,
    cuts_table,
    job_dir,
    load_records,
    load_truths,
    run_dirs,
    select,
    steal_summary,
    time_to_diagnosis,
    to_diag_record,
)

BASELINE = "rules"
FAMILY = ("statistical", "llm_haiku", "llm_opus")  # V02_DESIGN.md step 4
VARIANT = llm_method.V02_FROZEN_VARIANT
MODELS = {"llm_haiku": "claude-haiku-5-5", "llm_opus": "claude-opus-5-5"}
SUBSET_SEED = "subset:35001"
SUBSET_PER_CONDITION = 5  # D-179 budget: Haiku extras on 65 runs
N_COMPONENTS = len(V02.components) + 1
N_PAIRS = len(V02.components) * len(FAULT_TYPES) + 1
RANDOM_BASELINES = {
    "top1_component": 1 / N_COMPONENTS,
    "top3_component": 3 / N_COMPONENTS,
    "top1_pair": 1 / N_PAIRS,
    "top3_pair": 3 / N_PAIRS,
}
HAIKU_JOBS = (
    Job("llm_haiku", FULL, MAIN_CUT, 1, False),
    Job("llm_haiku", APP_ONLY, MAIN_CUT, 1, False),
    Job("llm_haiku", FULL, MAIN_CUT, 2, True),
    Job("llm_haiku", FULL, MAIN_CUT, 3, True),
    Job("llm_haiku", FULL, 15.0, 1, True),
    Job("llm_haiku", FULL, 30.0, 1, True),
    Job("llm_haiku", FULL, 60.0, 1, True),
)
OPUS_JOB = Job("llm_opus", FULL, MAIN_CUT, 1, False)


def condition(run_dir: Path) -> str:
    """Fault id, or the control type (fault name) for a control: the subset and
    the per-control-type table use it."""
    gt = load_ground_truth(run_dir)
    return gt["fault_name"] if gt["fault_id"] == NONE else gt["fault_id"]


def draw_subset(conditions: dict[str, str], verified: set[str], seed: str = SUBSET_SEED) -> list:
    """Seeded, stratified: 5 verified runs per condition (10 faults, 3 control
    types), from the run ids sorted. Depends only on run ids and conditions."""
    rng = random.Random(seed)
    by: dict[str, list[str]] = defaultdict(list)
    for rid, c in sorted(conditions.items()):
        if rid in verified:
            by[c].append(rid)
    chosen = []
    for c in sorted(by):
        if len(by[c]) < SUBSET_PER_CONDITION:
            raise ValueError(f"{c}: {len(by[c])} runs, subset needs {SUBSET_PER_CONDITION}")
        chosen += rng.sample(by[c], SUBSET_PER_CONDITION)
    return sorted(chosen)


# Free methods


def free_methods(view_kind: str) -> dict:
    return {
        "rules": functools.partial(rules.diagnose, params=rules.V02_FROZEN_RULE_PARAMS),
        "statistical": functools.partial(
            statistical.diagnose, params=statistical.V02_FROZEN_STAT_PARAMS[view_kind]
        ),
        "random": random_baseline.diagnose,
    }


def free_run(run_dir: Path) -> list[dict]:
    incident = load_incident_time(run_dir)
    out = []
    for cut in CUTS:
        for kind in VIEWS:
            view = load_view(run_dir, kind, cut_s=cut, topology=V02)
            for name, fn in free_methods(kind).items():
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


# LLM


def _base(run_dir: Path, job: Job) -> dict:
    return {
        "run_id": run_dir.name,
        "method": job.method,
        "view": job.view,
        "cut_s": job.cut_s,
        "sample": job.sample,
        "model": MODELS[job.method],
        "variant": VARIANT,
        "topology": V02.name,
        "purpose": f"v02test:{job.method}:{job.view}:{int(job.cut_s)}:s{job.sample}:{run_dir.name}",
    }


def _failed(base: dict, error: str) -> dict:
    return {
        **base,
        "candidates": None,
        "error": error,
        "parse_failure": None,
        "stop_reason": None,
        "input_tokens": None,
        "output_tokens": None,
        "thinking_tokens": None,
        "compute_s": None,
        "cost_eur": None,
    }


def build(view, incident, model):
    return llm_method.build_request(view, incident, model, variant=VARIANT)


def llm_record(run_dir: Path, job: Job, client, guard) -> dict:
    from blastradius.llm.budget import BudgetError
    from blastradius.scripts.llm_dev import run_one

    base = _base(run_dir, job)
    try:
        rec = run_one(
            run_dir, job.view, base["model"], client, guard, base["purpose"], build,
            job.cut_s, topology=V02,
        )  # fmt: skip
    except BudgetError:
        raise  # the guard refused: stop, nothing was called
    except Exception as exc:  # API error: counted as wrong, not re-run (D-149)
        return _failed(base, f"{type(exc).__name__}: {exc}")
    rec.update(base)
    rec["error"] = None
    rec["compute_s"] = rec.pop("seconds")
    rec["cost_eur"] = guard.prices.cost_eur(
        base["model"], "standard", rec["input_tokens"], rec["output_tokens"]
    )
    return rec


def opus_items(dirs: list[Path], out: Path, verified: set[str]):
    """Batch items for the Opus job: every verified run without a record."""
    from blastradius.llm.batch import BatchItem

    jdir = job_dir(out, OPUS_JOB)
    items, meta = [], {}
    for d in dirs:
        if d.name not in verified or (jdir / f"{d.name}.json").exists():
            continue
        view = load_view(d, FULL, cut_s=MAIN_CUT, topology=V02)
        req = build(view, load_incident_time(d), MODELS["llm_opus"])
        model, max_tokens = req.pop("model"), req.pop("max_tokens")
        base = _base(d, OPUS_JOB)
        items.append(BatchItem(d.name, model, max_tokens, req, base["purpose"]))
        meta[d.name] = (base, req)
    return items, meta


def opus_record(base: dict, req: dict, resp, error: str | None, prices) -> dict:
    if resp is None:
        return _failed(base, error or "batch failure")
    parsed = llm_method.parse_answer(resp.text, resp.stop_reason, V02)
    u = resp.usage
    return {
        **base,
        "api": "batch",
        "system": req["system"],
        "user": req["messages"][0]["content"],
        "stop_reason": resp.stop_reason,
        "answer_text": resp.text,
        "parse_failure": parsed.failure,
        "candidates": _cands(parsed.diagnosis),
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "thinking_tokens": u.thinking_tokens,
        "error": None,
        "compute_s": None,  # batch: no per-request time
        "cost_eur": prices.cost_eur(base["model"], "batch", u.input_tokens, u.output_tokens),
    }


# Report


def primary(main_recs, truths: dict, family: list[str], alpha: float = 0.05) -> dict:
    """Two families, each method in `family` against the rule baseline, full view,
    cut 120 s, sample 1: (1) top-1 component on the fault runs, (2) false alarm on
    the controls (paired 'top-1 is none'). Exact McNemar; Holm over all tests of
    both families together; paired bootstrap CI of the difference."""
    kept = {r: t for r, t in truths.items() if t.verified}
    cell: dict = defaultdict(dict)
    for rec in main_recs:
        if rec.view == FULL and rec.run_id in kept:
            cell[rec.method][rec.run_id] = rec.diagnosis
    faults = sorted(r for r, t in kept.items() if not t.is_control)
    ctrls = sorted(r for r, t in kept.items() if t.is_control)

    def flags(method: str, runs: list[str], fam: str) -> list[bool]:
        got = cell.get(method, {})
        missing = [r for r in runs if r not in got]
        if missing:
            raise ValueError(f"{method} is missing {len(missing)} runs for family {fam}")
        if fam == "top1_component":
            return [score(got[r], kept[r])["top1_component"] for r in runs]
        # correct control: top-1 is none; a failed diagnosis is a false alarm
        return [got[r] is not None and got[r].top.component == NONE for r in runs]

    tests, pvals = {}, {}
    for fam, runs in (("top1_component", faults), ("false_alarm", ctrls)):
        base = flags(BASELINE, runs, fam)
        for m in family:
            f = flags(m, runs, fam)
            mc = mcnemar_exact(f, base)
            boot = paired_bootstrap_diff(f, base, 10_000, 0)
            if fam == "false_alarm":  # report as false alarm rate difference
                boot = {"diff": -boot["diff"], "lo": -boot["hi"], "hi": -boot["lo"]}
            key = f"{fam}:{m}"
            tests[key] = {"family": fam, "method": m, "n": len(f), "b": mc.b, "c": mc.c,
                          "p": mc.p_value, **boot}  # fmt: skip
            pvals[key] = mc.p_value
    for k, h in holm(pvals, alpha).items():
        tests[k].update(p_holm=h["p_holm"], reject=h["reject"])
    return {"view": FULL, "cut_s": MAIN_CUT, "baseline": BASELINE, "family": family,
            "alpha": alpha, "holm_tests": len(pvals), "tests": tests}  # fmt: skip


def per_control_type(recs: list[dict], truths: dict, conds: dict[str, str]) -> dict:
    out: dict = {}
    for r in select(recs, MAIN_CUT):
        t = truths[r["run_id"]]
        if not t.verified or not t.is_control:
            continue
        cell = out.setdefault(r["method"], {}).setdefault(r["view"], {})
        alarms, n = cell.get(conds[r["run_id"]], (0, 0))
        alarm = r["candidates"] is None or r["candidates"][0][0] != NONE
        cell[conds[r["run_id"]]] = (alarms + alarm, n + 1)
    return {
        m: {v: {c: dataclasses.asdict(wilson(*an)) for c, an in sorted(cs.items())}
            for v, cs in vs.items()}
        for m, vs in sorted(out.items())
    }  # fmt: skip


def llm_cost_summary(recs: list[dict]) -> dict:
    groups: dict = defaultdict(list)
    for r in recs:
        if r["method"].startswith("llm_"):
            groups[f"{r['method']}/{r['view']}/{int(r['cut_s'])}/s{r['sample']}"].append(r)
    return {
        k: {
            "calls": len(rows),
            "api_errors": sum(r["error"] is not None for r in rows),
            "parse_failures": sum(r.get("parse_failure") is not None for r in rows),
            "cost_eur_total": sum(r["cost_eur"] or 0.0 for r in rows),
            "input_tokens_mean": (
                sum(r["input_tokens"] for r in rows if r["input_tokens"])
                / max(1, sum(1 for r in rows if r["input_tokens"]))
            ),
        }
        for k, rows in sorted(groups.items())
    }


def primary_markdown(pr: dict) -> str:
    lines = [
        "",
        "## Primary comparisons (preregistered, D-191)",
        "",
        f"Full view, cut 120 s, sample 1; each method against {pr['baseline']}; exact "
        f"McNemar; Holm over all {pr['holm_tests']} tests, alpha {pr['alpha']}. "
        "diff is method minus rules (accuracy for top-1, false alarm rate for controls).",
        "",
        "| Family | Method | n | b | c | p | p (Holm) | reject | diff [95% CI] |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for t in pr["tests"].values():
        lines.append(
            f"| {t['family']} | {t['method']} | {t['n']} | {t['b']} | {t['c']} | {t['p']:.4f} "
            f"| {t['p_holm']:.4f} | {'yes' if t['reject'] else 'no'} | "
            f"{t['diff']:+.3f} [{t['lo']:+.3f}, {t['hi']:+.3f}] |"
        )
    return "\n".join(lines) + "\n"


def report(root: Path, out: Path) -> dict:
    dirs = run_dirs(root)
    truths = load_truths(dirs)
    conds = {d.name: condition(d) for d in dirs}
    subset = set(json.loads((out / "subset.json").read_text())["runs"])
    recs = load_records(out)
    main_recs = [to_diag_record(r) for r in select(recs, MAIN_CUT)]
    present = {r.method for r in main_recs}
    family = [m for m in FAMILY if m in present]
    main = evaluate(main_recs, list(truths.values()), BASELINE, family=[])
    main["random_baselines"] = RANDOM_BASELINES
    pr = primary(main_recs, truths, family)
    main["primary"] = {
        "view": FULL, "metric": "top1_component", "baseline": BASELINE, "family": family,
        "alpha": pr["alpha"],
        "tests": {t["method"]: t for t in pr["tests"].values() if t["family"] == "top1_component"},
    }  # fmt: skip
    per_class: dict = defaultdict(int)
    for rid in truths:
        per_class[conds[rid]] += 1
    res = {
        "system": "v0.2",
        "test_set": {"runs": len(truths), "per_condition": dict(sorted(per_class.items()))},
        "family": family,
        "variant": VARIANT,
        "prompt_sha256": llm_method.prompt_sha256(VARIANT, V02),
        "frozen": {
            "rules": dataclasses.asdict(rules.V02_FROZEN_RULE_PARAMS),
            "statistical": {
                v: dataclasses.asdict(p) for v, p in statistical.V02_FROZEN_STAT_PARAMS.items()
            },
        },
        "main": main,
        "primary": pr,
        "per_control_type": per_control_type(recs, truths, conds),
        "subset": sorted(subset),
        "cuts_all": cuts_table(
            [r for r in recs if not r["method"].startswith("llm_")], truths, set(truths)
        ),
        "cuts_subset": cuts_table(recs, truths, subset),
        "ttd_all": time_to_diagnosis(recs, truths, set(truths)),
        "ttd_subset": time_to_diagnosis(recs, truths, subset),
        "llm_costs": llm_cost_summary(recs),
        "agreement": agreement(recs, subset),
        "steal": steal_summary(dirs, truths),
    }
    (out / "results.json").write_text(json.dumps(res, indent=1, default=str))
    md = to_markdown(main).split("## Primary comparison")[0] + primary_markdown(pr)
    (out / "results.md").write_text(md)
    return res


# Commands


def cmd_subset(args) -> None:
    dirs = run_dirs(args.root)
    truths = load_truths(dirs)
    conds = {d.name: condition(d) for d in dirs}
    runs = draw_subset(conds, {r for r, t in truths.items() if t.verified})
    per: dict = defaultdict(int)
    for r in runs:
        per[conds[r]] += 1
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
    for job in HAIKU_JOBS:
        jdir = job_dir(args.out, job)
        jdir.mkdir(parents=True, exist_ok=True)
        for d in run_dirs(args.root):
            if not truths[d.name].verified or (job.subset_only and d.name not in subset):
                continue
            path = jdir / f"{d.name}.json"
            if path.exists():  # never call twice for the same job and run
                continue
            path.write_text(json.dumps(llm_record(d, job, client, guard), indent=1))
        print(json.dumps({"job": str(jdir.relative_to(args.out)),
                          "files": len(list(jdir.glob("*.json"))),
                          "ledger_eur": round(guard.state().settled_eur, 4)}),
              flush=True)  # fmt: skip


def cmd_opus(args, client=None, backend=None, sleep=time.sleep) -> None:
    from blastradius.llm.batch import AnthropicBatchBackend, run_batch_job
    from blastradius.scripts.llm_dev import make_guard, read_api_key, real_client

    guard = make_guard(args.cap, args.ledger, args.prices)
    dirs = run_dirs(args.root)
    truths = load_truths(dirs)
    items, meta = opus_items(dirs, args.out, {r for r, t in truths.items() if t.verified})
    jdir = job_dir(args.out, OPUS_JOB)
    jdir.mkdir(parents=True, exist_ok=True)
    if not items:
        print(json.dumps({"job": "llm_opus", "to_submit": 0}))
        return
    if backend is None:
        from blastradius.llm.anthropic_backend import make_sdk_client

        backend = AnthropicBatchBackend(
            make_sdk_client(api_key=read_api_key(args.env), max_retries=0)
        )
    client = client or real_client(args.env)

    def on_result(item, resp, error) -> None:
        base, req = meta[item.custom_id]
        rec = opus_record(base, req, resp, error, guard.prices)
        (jdir / f"{item.custom_id}.json").write_text(json.dumps(rec, indent=1))

    summary = run_batch_job(
        guard, client, backend, items, args.out / "batch_state", on_result, sleep=sleep
    )
    print(json.dumps({"job": "llm_opus", "summary": dataclasses.asdict(summary),
                      "ledger_eur": round(guard.state().settled_eur, 4)}))  # fmt: skip


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="blastradius.scripts.evaluate_v02")
    p.add_argument("command", choices=("subset", "free", "llm", "opus", "report"))
    p.add_argument("root", type=Path, help="recordings/v02/test")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cap", type=float, default=10.0)  # D-175
    p.add_argument("--ledger", type=Path, default=Path("llm_spend/ledger.jsonl"))
    p.add_argument("--prices", type=Path, default=Path("llm_spend/prices.yaml"))
    p.add_argument("--env", type=Path, default=Path(".env"))
    args = p.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.command == "report":
        res = report(args.root, args.out)
        print(json.dumps({"family": res["family"], "written": str(args.out / "results.md")}))
    else:
        {"subset": cmd_subset, "free": cmd_free, "llm": cmd_llm, "opus": cmd_opus}[args.command](
            args
        )


if __name__ == "__main__":
    main()
