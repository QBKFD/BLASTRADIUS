"""Development runs of the LLM method through the budget guard (NIGHT_PLAN 3).

  uv run python -m blastradius.scripts.llm_dev smoke RUN_DIR [RUN_DIR ...] --out DIR
  uv run python -m blastradius.scripts.llm_dev tokens RUN_DIR [...] --model M --out DIR

Every call goes through `BudgetGuard` with the cap given by `--cap` (EUR). The API
key is read from `.env` (ANTHROPIC_API_KEY) and never printed or written.

`smoke` checks the pipeline end to end (summary, call, parse, score) and prints
only whether each step worked. The score goes to the output file unread: debug
recordings are never used for tuning or results (D-111). `tokens` records input,
output and thinking tokens per call and prints only those; diagnoses are written
to the output files and not printed.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from blastradius.eval.scoring import score, truth_from_ground_truth
from blastradius.llm.budget import BudgetGuard, LLMClient, load_prices
from blastradius.rca import llm_method
from blastradius.rca.recording import FULL, VIEWS, load_ground_truth, load_incident_time, load_view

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
) -> dict:
    """One diagnosis. Returns the request text, usage and parsed answer."""
    incident = load_incident_time(run_dir)
    view = load_view(run_dir, kind, cut_s=CUT_S)
    request = build(view, incident, model)
    user_text = request["messages"][0]["content"]
    t0 = time.perf_counter()
    resp = guard.call(client, purpose=purpose, **request)
    seconds = time.perf_counter() - t0
    parsed = llm_method.parse_answer(resp.text, resp.stop_reason)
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


def main(argv: list[str] | None = None, client: LLMClient | None = None) -> list[dict]:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.llm_dev")
    parser.add_argument("command", choices=("smoke", "tokens"))
    parser.add_argument("run_dirs", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default=llm_method.DEV_MODEL)
    parser.add_argument("--view", default=FULL, choices=VIEWS)
    parser.add_argument("--cap", type=float, required=True, help="EUR cap for the guard")
    parser.add_argument("--ledger", type=Path, default=Path("llm_spend/ledger.jsonl"))
    parser.add_argument("--prices", type=Path, default=Path("llm_spend/prices.yaml"))
    parser.add_argument("--env", type=Path, default=Path(".env"))
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    guard = make_guard(args.cap, args.ledger, args.prices)
    client = client or real_client(args.env)
    fn = cmd_smoke if args.command == "smoke" else cmd_tokens
    status = fn(args, client, guard)
    st = guard.state()
    out = {"calls": status, "ledger_settled_eur": round(st.settled_eur, 6),
           "ledger_open_eur": round(st.open_reserved_eur, 6)}  # fmt: skip
    print(json.dumps(out, indent=1))
    return status


if __name__ == "__main__":
    main()
