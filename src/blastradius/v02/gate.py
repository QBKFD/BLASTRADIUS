"""Gate before the v0.2 dev set (D-182): every condition must hold, or stop.

  python -m blastradius.v02.gate --debug recordings/v02/debug \\
      --headroom recordings/v02/headroom-30 [--headroom ...] --out FILE

Conditions (owner, 2026-12-02):
  1. headroom passed at some rate (capacity rules 1 to 6);
  2. every fault is visible in at least one raw signal the methods get (D-178);
  3. G15: the share of the gateway's checker calls that fail in the fault window
     is at least 50%;
  4. no Coach unit changed state in any run (headroom and debug);
  5. no qdisc left after any run (post-run check clean).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from blastradius.v02 import capacity, visibility

G15_NAME = "gateway_checker_timeout_20ms"
G15_MIN_SHARE = 0.5


def _runs(root: Path) -> list[Path]:
    out = []
    for line in (root / "runs.jsonl").read_text().splitlines():
        rec = json.loads(line)
        if "run_id" in rec and "reset_failed" not in rec:
            out.append(root / rec["run_id"])
    return out


def run_checks(run_dir: Path) -> dict:
    m = json.loads((run_dir / "manifest.json").read_text())
    before = m.get("reset", {}).get("coach")
    post = m["checks"].get("post_run", {})
    return {
        "run_id": run_dir.name,
        "coach_unchanged": bool(before and post.get("coach"))
        and capacity.coach_unchanged(before, post["coach"]),
        "qdisc_clean": post.get("clean") is True,
    }


def gate(debug: Path, headroom: list[Path]) -> dict:
    head = capacity.evaluate_roots(headroom)
    vis = visibility.check_roots([debug])
    g15 = [r for r in vis["runs"] if r["fault_name"] == G15_NAME]
    g15_share = g15[0]["key_values"]["calls->checker.error_share"] if g15 else None
    runs = [run_checks(r) for root in [*headroom, debug] for r in _runs(root)]
    conditions = {
        "1_headroom_passed": head.get("decision") == "load_rate",
        "2_every_fault_visible": bool(vis["by_fault"]) and not vis["not_visible"],
        "3_g15_share_ge_0.5": g15_share is not None and g15_share >= G15_MIN_SHARE,
        "4_coach_unchanged": bool(runs) and all(r["coach_unchanged"] for r in runs),
        "5_no_qdisc_left": bool(runs) and all(r["qdisc_clean"] for r in runs),
    }
    return {
        "passed": all(conditions.values()),
        "conditions": conditions,
        "load_rps": head.get("load_rps"),
        "headroom": {k: v for k, v in head.items() if k != "runs"},
        "g15_checker_call_failure_share": g15_share,
        "not_visible": vis["not_visible"],
        "visible_kinds_by_fault": vis["by_fault"],
        "controls": vis["controls"],
        "runs": runs,
    }


def main() -> None:
    p = argparse.ArgumentParser(prog="blastradius.v02.gate")
    p.add_argument("--debug", type=Path, required=True)
    p.add_argument("--headroom", type=Path, action="append", required=True)
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()
    text = json.dumps(gate(args.debug, args.headroom), indent=1, default=str)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
