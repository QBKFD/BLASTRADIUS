"""Load headroom rule D-121, evaluated on one debug run.

  .venv/bin/python -m blastradius.scripts.headroom recordings/debug/<run_id>

Conditions (all must hold):
  1. no container OOM-killed or restarted: manifest container_changes empty and
     cgroup memory.events oom_kill unchanged for every container during the run;
  2. gateway CPU throttled for at most 10% of the fault window: increase of
     cpu.stat throttled_usec over [inject issued, revert issued] / window length
     (share of throttled CFS periods reported too);
  3. load generator lag p99 over the whole run <= 50 ms (D-079);
  4. trace completeness >= 0.99 (manifest).
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from blastradius.loadgen.runner import percentile, read_records

THROTTLE_LIMIT = 0.10
LAG_P99_LIMIT_MS = 50.0
COMPLETENESS_LIMIT = 0.99
GATEWAY = "blastradius-gateway-1"


def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def read_cgroup_csv(path: Path) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    with path.open() as f:
        for row in csv.DictReader(f):
            out[row["container"]].append(
                {
                    k: float(v) if k == "ts" else (int(v) if v not in ("", None) else None)
                    for k, v in row.items()
                    if k != "container"
                }
            )
    return out


def value_at(rows: list[dict], t: float, key: str) -> tuple[float, int] | None:
    """Last sample at or before t (or the first after it if none is before)."""
    before = [r for r in rows if r["ts"] <= t]
    r = before[-1] if before else (rows[0] if rows else None)
    return None if r is None else (r["ts"], r[key])


def throttle_share(rows: list[dict], start: float, end: float) -> dict:
    a, b = value_at(rows, start, "throttled_usec"), value_at(rows, end, "throttled_usec")
    pa, pb = value_at(rows, start, "nr_periods"), value_at(rows, end, "nr_periods")
    ta, tb = value_at(rows, start, "nr_throttled"), value_at(rows, end, "nr_throttled")
    if a is None or b is None or b[0] <= a[0]:
        return {"share": None}
    span = b[0] - a[0]
    periods = pb[1] - pa[1]
    return {
        "share": (b[1] - a[1]) / 1e6 / span,
        "throttled_s": (b[1] - a[1]) / 1e6,
        "measured_span_s": round(span, 3),
        "throttled_periods_share": (tb[1] - ta[1]) / periods if periods else None,
    }


def oom_increases(cg: dict[str, list[dict]]) -> dict[str, int]:
    out = {}
    for name, rows in cg.items():
        kills = [r["oom_kill"] for r in rows]
        # A restarted container starts a new cgroup at 0; count any drop as a reset.
        inc = sum(max(0, b - a) for a, b in itertools.pairwise(kills))
        if inc:
            out[name] = inc
    return out


def evaluate(run_dir: Path, raw_dir: Path) -> dict:
    gt = json.loads((run_dir / "ground_truth.json").read_text())
    manifest = json.loads((run_dir / "manifest.json").read_text())
    cg = read_cgroup_csv(raw_dir / "cgroup.csv")
    start, end = _ts(gt["inject_issued_at"]), _ts(gt["revert_issued_at"])
    throttle = throttle_share(cg.get(GATEWAY, []), start, end)
    changes = manifest["checks"]["container_changes"]
    ooms = oom_increases(cg)
    records = read_records(run_dir / "requests.csv.gz")
    lags = [(r.sent_ts - r.planned_ts) * 1000 for r in records if r.sent_ts is not None]
    lag_p99 = percentile(lags, 99)
    ratio = manifest["trace_completeness"]["ratio"]
    conditions = {
        "no_oom_or_restart": not changes and not ooms,
        "gateway_throttle_le_10pct": throttle["share"] is not None
        and throttle["share"] <= THROTTLE_LIMIT,
        "lag_p99_le_50ms": lag_p99 is not None and lag_p99 <= LAG_P99_LIMIT_MS,
        "trace_completeness_ge_0.99": ratio >= COMPLETENESS_LIMIT,
    }
    return {
        "run_id": gt["run_id"],
        "fault_id": gt["fault_id"],
        "load_rps": manifest["load_rps"],
        "injection_verified": gt["injection_verified"],
        "container_changes": changes,
        "oom_kill_increases": ooms,
        "gateway_throttle": throttle,
        "lag_p99_ms": lag_p99,
        "trace_completeness": ratio,
        "conditions": conditions,
        "passed": all(conditions.values()) and gt["injection_verified"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.headroom")
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    raw = args.run_dir.parent / ".raw" / args.run_dir.name
    print(json.dumps(evaluate(args.run_dir, raw), indent=1, default=str))


if __name__ == "__main__":
    main()
