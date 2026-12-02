"""Development runs of the LLM method through the budget guard (NIGHT_PLAN 3).

  uv run python -m blastradius.scripts.llm_dev smoke RUN_DIR [RUN_DIR ...] --out DIR
  uv run python -m blastradius.scripts.llm_dev tokens RUN_DIR [...] --model M --out DIR
  uv run python -m blastradius.scripts.llm_dev tune RUN_DIR [...] --out DIR

Every call goes through `BudgetGuard` with the cap given by `--cap` (EUR). The API
key is read from `.env` (ANTHROPIC_API_KEY) and never printed or written.

`smoke` checks the pipeline end to end (summary, call, parse, score) and prints
only whether each step worked. The score goes to the output file unread: debug
recordings are never used for tuning or results (D-111). `tokens` records input,
output and thinking tokens per call and prints only those; diagnoses are written
to the output files and not printed.

`tune` runs the D-169 procedure: each summary variant once on every run (full
view, Haiku), one record file per variant and run. A run whose record file
already exists is not called again, so an interrupted job resumes without
re-running any answer. Then it scores and selects as D-169 says.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import statistics
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from blastradius.eval.scoring import METRICS, Truth, score, truth_from_ground_truth
from blastradius.eval.stats import wilson
from blastradius.llm.budget import BudgetError, BudgetGuard, LLMClient, load_prices
from blastradius.rca import llm_method
from blastradius.rca.recording import FULL, VIEWS, load_ground_truth, load_incident_time, load_view
from blastradius.rca.topology import TOPOLOGIES, V01, Topology

CUT_S = 120.0  # same evidence window as the other methods (D-133, D-167)
KEY_NAME = "ANTHROPIC_API_KEY"


def read_api_key(path: Path = Path(".env")) -> str:
    """The key from a KEY=value file. Raises without showing any of the value."""
    for line in Path(path).read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == KEY_NAME and value.strip():
            return value.strip().strip('"').strip("'")
    raise RuntimeError(f"no {KEY_NAME} line in {path}")


def real_client(env_path: Path = Path(".env")) -> LLMClient:
    from blastradius.llm.anthropic_backend import AnthropicBackend, make_sdk_client

    return AnthropicBackend(make_sdk_client(api_key=read_api_key(env_path), max_retries=0))


def make_guard(cap_eur: float, ledger: Path, prices: Path) -> BudgetGuard:
    return BudgetGuard(load_prices(prices), ledger, cap_eur=cap_eur)


def _raw_usage(raw: Any) -> dict | None:
    usage = getattr(raw, "usage", None)
    if usage is None:
        return None
    to_dict = getattr(usage, "to_dict", None)
    return to_dict() if callable(to_dict) else None


def run_one(
    run_dir: Path,
    kind: str,
    model: str,
    client: LLMClient,
    guard: BudgetGuard,
    purpose: str,
    build: Callable[..., dict] = llm_method.build_request,
    cut_s: float = CUT_S,
    topology: Topology = V01,
) -> dict:
    """One diagnosis. Returns the request text, usage and parsed answer."""
    incident = load_incident_time(run_dir)
    view = load_view(run_dir, kind, cut_s=cut_s, topology=topology)
    request = build(view, incident, model)
    user_text = request["messages"][0]["content"]
    t0 = time.perf_counter()
    resp = guard.call(client, purpose=purpose, **request)
    seconds = time.perf_counter() - t0
    parsed = llm_method.parse_answer(resp.text, resp.stop_reason, topology)
    u = resp.usage
    return {
        "run_id": run_dir.name,
        "view": kind,
        "model": model,
        "purpose": purpose,
        "system": request["system"],
        "user": user_text,
        "summary_chars": len(user_text),
        "summary_tokens_estimate": llm_method.estimate_tokens(user_text, 3.0),
        "stop_reason": resp.stop_reason,
        "answer_text": resp.text,
        "parse_failure": parsed.failure,
        "candidates": None
        if parsed.diagnosis is None
        else [[c.component, c.fault_type] for c in parsed.diagnosis.candidates],
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "thinking_tokens": u.thinking_tokens,
        "raw_usage": _raw_usage(resp.raw),
        "seconds": round(seconds, 2),
    }


def _diagnosis(rec: dict):
    from blastradius.rca.types import Candidate, Diagnosis

    if rec["candidates"] is None:
        return None
    return Diagnosis(tuple(Candidate(c, t) for c, t in rec["candidates"]))


def cmd_smoke(args: argparse.Namespace, client: LLMClient, guard: BudgetGuard) -> list[dict]:
    status = []
    for run_dir in args.run_dirs:
        rec = run_one(run_dir, FULL, args.model, client, guard, f"smoke:{run_dir.name}")
        truth = truth_from_ground_truth(load_ground_truth(run_dir))
        rec["score"] = score(_diagnosis(rec), truth)  # written, not printed (D-111)
        (args.out / f"{run_dir.name}.json").write_text(json.dumps(rec, indent=1))
        status.append({
            "run_id": run_dir.name,
            "summary_tokens_estimate": rec["summary_tokens_estimate"],
            "input_tokens": rec["input_tokens"],
            "output_tokens": rec["output_tokens"],
            "thinking_tokens": rec["thinking_tokens"],
            "stop_reason": rec["stop_reason"],
            "parsed": rec["parse_failure"] is None,
            "parse_failure": rec["parse_failure"],
            "n_candidates": None if rec["candidates"] is None else len(rec["candidates"]),
            "scored": isinstance(rec["score"], dict),
            "seconds": rec["seconds"],
        })  # fmt: skip
    return status


def cmd_tokens(args: argparse.Namespace, client: LLMClient, guard: BudgetGuard) -> list[dict]:
    status = []
    for run_dir in args.run_dirs:
        rec = run_one(run_dir, args.view, args.model, client, guard, f"measure:{run_dir.name}")
        (args.out / f"{args.model}-{run_dir.name}.json").write_text(json.dumps(rec, indent=1))
        status.append({k: rec[k] for k in (
            "run_id", "model", "summary_tokens_estimate", "input_tokens", "output_tokens",
            "thinking_tokens", "raw_usage", "stop_reason", "seconds")})  # fmt: skip
        status[-1]["parsed"] = rec["parse_failure"] is None
    return status


def _tune_record(
    run_dir: Path, variant: str, model: str, client, guard, topology: Topology = V01
) -> dict:
    build = functools.partial(llm_method.build_request, variant=variant)
    purpose = f"tune:{variant}:{run_dir.name}"
    try:
        rec = run_one(run_dir, FULL, model, client, guard, purpose, build, topology=topology)
        rec["error"] = None
    except BudgetError:
        raise  # the guard refused: stop the job, nothing was called
    except Exception as exc:  # API error: counted as wrong, not re-run (D-149)
        rec = {"run_id": run_dir.name, "view": FULL, "model": model, "purpose": purpose,
               "error": f"{type(exc).__name__}: {exc}", "candidates": None,
               "parse_failure": None, "stop_reason": None, "input_tokens": None,
               "output_tokens": None, "thinking_tokens": None}  # fmt: skip
    rec["variant"] = variant
    return rec


def variant_report(records: list[dict], truths: dict[str, Truth], prices, model: str) -> dict:
    """D-169 report for one variant. `records` has one record per run."""
    faults = [r for r in records if not truths[r["run_id"]].is_control]
    controls = [r for r in records if truths[r["run_id"]].is_control]
    scored = {r["run_id"]: score(_diagnosis(r), truths[r["run_id"]]) for r in records}
    out: dict = {"runs": len(records), "fault_runs": len(faults), "controls": len(controls)}
    for m in METRICS:
        k = sum(scored[r["run_id"]][m] for r in faults)
        out[m] = dataclasses.asdict(wilson(k, len(faults)))
    per_fault: dict = {}
    for r in faults:
        t = truths[r["run_id"]]
        pf = per_fault.setdefault(t.fault_id, {"runs": 0, "top1_component": 0, "top1_pair": 0})
        pf["runs"] += 1
        pf["top1_component"] += scored[r["run_id"]]["top1_component"]
        pf["top1_pair"] += scored[r["run_id"]]["top1_pair"]
    out["per_fault"] = dict(sorted(per_fault.items()))
    out["false_alarms"] = sum(
        r["candidates"] is None or r["candidates"][0][0] != "none" for r in controls
    )
    out["parse_failures"] = sum(r["parse_failure"] is not None for r in records)
    out["api_errors"] = sum(r.get("error") is not None for r in records)
    stops: dict = {}
    for r in records:
        stops[str(r["stop_reason"])] = stops.get(str(r["stop_reason"]), 0) + 1
    out["stop_reasons"] = stops
    ins = [r["input_tokens"] for r in records if r["input_tokens"] is not None]
    outs = [r["output_tokens"] for r in records if r["output_tokens"] is not None]
    out["input_tokens"] = {"mean": statistics.mean(ins) if ins else None,
                           "max": max(ins, default=None)}  # fmt: skip
    out["output_tokens"] = {"mean": statistics.mean(outs) if outs else None,
                            "max": max(outs, default=None)}  # fmt: skip
    out["thinking_tokens_total"] = sum(r["thinking_tokens"] or 0 for r in records)
    out["cost_eur"] = sum(
        prices.cost_eur(model, "standard", r["input_tokens"], r["output_tokens"])
        for r in records
        if r["input_tokens"] is not None
    )
    return out


def select_variant(reports: dict[str, dict]) -> str:
    """D-169 order: accuracy, then false alarms, then mean input tokens, then V1-V3."""
    order = list(llm_method.VARIANTS)

    def key(v: str):
        r = reports[v]
        mean_in = r["input_tokens"]["mean"]
        return (-r["top1_component"]["k"], r["false_alarms"],
                float("inf") if mean_in is None else mean_in, order.index(v))  # fmt: skip

    return min(reports, key=key)


def cmd_tune(args: argparse.Namespace, client: LLMClient, guard: BudgetGuard) -> list[dict]:
    truths = {d.name: truth_from_ground_truth(load_ground_truth(d)) for d in args.run_dirs}
    unverified = sorted(k for k, t in truths.items() if not t.verified)
    runs = [d for d in args.run_dirs if d.name not in unverified]  # D-149
    reports = {}
    for variant in llm_method.VARIANTS:
        vdir = args.out / variant
        vdir.mkdir(parents=True, exist_ok=True)
        records = []
        for run_dir in runs:
            path = vdir / f"{run_dir.name}.json"
            if path.exists():  # never call twice for the same variant and run
                records.append(json.loads(path.read_text()))
                continue
            rec = _tune_record(run_dir, variant, args.model, client, guard, args.topo)
            path.write_text(json.dumps(rec, indent=1))
            records.append(rec)
        reports[variant] = variant_report(records, truths, guard.prices, args.model)
    chosen = select_variant(reports)
    result = {
        "procedure": "D-169",
        "model": args.model,
        "cut_s": CUT_S,
        "view": FULL,
        "unverified_dropped": unverified,
        "variants": reports,
        "chosen": chosen,
        "topology": args.topo.name,
        "prompt_sha256": {v: llm_method.prompt_sha256(v, args.topo) for v in llm_method.VARIANTS},
    }
    (args.out / "tune.json").write_text(json.dumps(result, indent=1))  # fmt: skip
    return [result]


def main(argv: list[str] | None = None, client: LLMClient | None = None) -> list[dict]:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.llm_dev")
    parser.add_argument("command", choices=("smoke", "tokens", "tune"))
    parser.add_argument("run_dirs", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default=llm_method.DEV_MODEL)
    parser.add_argument("--view", default=FULL, choices=VIEWS)
    parser.add_argument("--cap", type=float, required=True, help="EUR cap for the guard")
    parser.add_argument("--ledger", type=Path, default=Path("llm_spend/ledger.jsonl"))
    parser.add_argument("--prices", type=Path, default=Path("llm_spend/prices.yaml"))
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--topology", default=V01.name, choices=sorted(TOPOLOGIES))
    args = parser.parse_args(argv)
    args.topo = TOPOLOGIES[args.topology]
    args.out.mkdir(parents=True, exist_ok=True)
    guard = make_guard(args.cap, args.ledger, args.prices)
    client = client or real_client(args.env)
    fn = {"smoke": cmd_smoke, "tokens": cmd_tokens, "tune": cmd_tune}[args.command]
    status = fn(args, client, guard)
    st = guard.state()
    out = {"calls": status, "ledger_settled_eur": round(st.settled_eur, 6),
           "ledger_open_eur": round(st.open_reserved_eur, 6)}  # fmt: skip
    print(json.dumps(out, indent=1))
    return status


if __name__ == "__main__":
    main()
