"""Pipeline check on debug recordings: loader -> methods -> scorer, end to end.

  uv run python -m blastradius.scripts.pipeline_check RUN_DIR [RUN_DIR ...] --out DIR

Reports whether each step runs, with counts and timings. It does not print
diagnoses or accuracy: debug recordings are never used for tuning (D-111), so the
scorer's output is written to DIR/scores.json unread and only its keys are shown.
"""

from __future__ import annotations

import argparse
import json
import time
import traceback
from pathlib import Path

from blastradius.eval import scoring
from blastradius.rca import random_baseline, rules, statistical
from blastradius.rca.recording import VIEWS, load_incident_time, load_view

CUTS = (15.0, 30.0, 60.0, 120.0)
METHODS = {
    "rules": rules.diagnose,
    "statistical": statistical.diagnose,
    "random": random_baseline.diagnose,
}


def check_loads(run_dir: Path) -> dict:
    out: dict = {"run_id": run_dir.name, "views": {}}
    try:
        out["incident_time"] = load_incident_time(run_dir)
    except Exception as exc:
        out["error"] = f"incident: {type(exc).__name__}: {exc}"
        return out
    for kind in VIEWS:
        for cut in (*CUTS, None):
            key = f"{kind}@{'all' if cut is None else int(cut)}"
            t0 = time.perf_counter()
            try:
                v = load_view(run_dir, kind, cut_s=cut)
                out["views"][key] = {
                    "ok": True,
                    "seconds": round(time.perf_counter() - t0, 2),
                    "spans": len(v.spans),
                    "series": len(v.series),
                    "requests": len(v.requests),
                    "docker_rows": None if v.docker is None else len(v.docker),
                    "vmstat_rows": None if v.vmstat is None else len(v.vmstat),
                }
            except Exception as exc:
                out["views"][key] = {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "trace": traceback.format_exc(limit=3),
                }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.pipeline_check")
    parser.add_argument("run_dirs", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    runs = sorted(args.run_dirs)

    loads = [check_loads(r) for r in runs]
    report: dict = {"runs": len(runs), "loads": loads}

    t0 = time.perf_counter()
    method_steps = {}
    for cut in CUTS:
        records, truths = scoring.diagnose_runs(runs, METHODS, cut_s=cut)
        errors = [
            {"run": r.run_id, "method": r.method, "view": r.view, "error": r.error}
            for r in records
            if r.error is not None
        ]
        method_steps[int(cut)] = {
            "diagnoses": len(records),
            "produced": sum(r.diagnosis is not None for r in records),
            "errors": errors,
            "max_seconds": round(max(r.compute_s for r in records), 3) if records else None,
        }
        if cut == 120.0:
            scored = scoring.evaluate(records, truths, bootstrap_resamples=200)
            (args.out / "scores.json").write_text(json.dumps(scored, indent=1, default=str))
            report["scorer"] = {"ran": True, "result_keys": sorted(scored)}
    report["methods"] = method_steps
    report["methods_seconds"] = round(time.perf_counter() - t0, 1)
    (args.out / "pipeline_check.json").write_text(json.dumps(report, indent=1, default=str))

    bad_loads = [
        (lr["run_id"], k) for lr in loads for k, v in lr["views"].items() if not v.get("ok")
    ] + [(lr["run_id"], lr["error"]) for lr in loads if "error" in lr]
    print(json.dumps(
        {
            "runs": len(runs),
            "view_loads": sum(len(lr["views"]) for lr in loads),
            "view_load_failures": bad_loads,
            "methods": {
                c: {k: (v if k != "errors" else len(v)) for k, v in m.items()}
                for c, m in method_steps.items()
            },
            "method_errors": [e for m in method_steps.values() for e in m["errors"]][:10],
            "scorer": report.get("scorer"),
            "methods_seconds": report["methods_seconds"],
        },
        indent=1,
    ))  # fmt: skip


if __name__ == "__main__":
    main()
