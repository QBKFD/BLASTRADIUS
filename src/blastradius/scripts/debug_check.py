"""Symptom check for debug runs (NIGHT_PLAN task 4). Reads one run directory,
including ground_truth.json, and prints per-component numbers for three windows:

  baseline  [incident - 120 s, incident)
  fault     [incident + 10 s, revert issued)     (first 10 s skipped: transient)
  recovery  [revert confirmed + 30 s, export end)

This is a test of the fault injection against FAULTS.md, not an RCA method; it
is never run on dev or test recordings.

  .venv/bin/python -m blastradius.scripts.debug_check recordings/debug/<run_id>
"""

from __future__ import annotations

import argparse
import csv
import gzip
import itertools
import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from blastradius.jaeger import spans_from_result
from blastradius.loadgen.runner import read_records

PORT_CALLEE = {"16379": "redis", "18001": "checker", "18002": "mock_llm"}
SERVER_NAMES = {
    "gateway": "POST /v1/chat",
    "checker": "POST /classify",
    "mock_llm": "POST /v1/messages",
}


def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def windows(gt: dict, export_end: float) -> dict[str, tuple[float, float]]:
    inc = _ts(gt["inject_confirmed_at"] or gt["inject_issued_at"])
    return {
        "baseline": (inc - 120.0, inc),
        "fault": (inc + 10.0, _ts(gt["revert_issued_at"])),
        "recovery": (_ts(gt["revert_confirmed_at"]) + 30.0, export_end),
    }


def _in(t: float, w: tuple[float, float]) -> bool:
    return w[0] <= t < w[1]


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(q / 100 * len(s)))], 1)


def client_view(run_dir: Path, ws: dict) -> dict:
    out = {}
    records = read_records(run_dir / "requests.csv.gz")
    for name, w in ws.items():
        rows = [r for r in records if r.sent_ts is not None and _in(r.sent_ts, w)]
        n = len(rows) or 1
        counts = Counter(r.status for r in rows)
        out[name] = {
            "requests": len(rows),
            "rps": round(len(rows) / (w[1] - w[0]), 2),
            "status_share": {k: round(v / n, 4) for k, v in sorted(counts.items())},
            "latency_p50_ms": _pct([r.latency_ms for r in rows if r.latency_ms], 50),
            "latency_p95_ms": _pct([r.latency_ms for r in rows if r.latency_ms], 95),
        }
    return out


def _callee(span) -> str | None:
    a = span.attributes
    for key in ("server.port", "net.peer.port"):
        if str(a.get(key, "")) in PORT_CALLEE:
            return PORT_CALLEE[str(a[key])]
    url = str(a.get("url.full") or a.get("http.url") or "")
    for port, callee in PORT_CALLEE.items():
        if f":{port}/" in url:
            return callee
    return None


def _status(span) -> str:
    a = span.attributes
    return str(a.get("http.response.status_code") or a.get("http.status_code") or "")


def trace_view(run_dir: Path, ws: dict) -> dict:
    spans = {}
    with gzip.open(run_dir / "traces.jsonl.gz", "rt") as f:
        for line in f:
            for s in spans_from_result(json.loads(line)):
                spans[(s.trace_id, s.span_id)] = s
    out: dict = {}
    for name, w in ws.items():
        sel = [s for s in spans.values() if _in(s.start_ns / 1e9, w)]
        dur = w[1] - w[0]
        servers: dict = {}
        for svc, op in SERVER_NAMES.items():
            ss = [s for s in sel if s.service == svc and s.name == op]
            durs = [(s.end_ns - s.start_ns) / 1e6 for s in ss]
            servers[svc] = {
                "rps": round(len(ss) / dur, 2),
                "status": dict(sorted(Counter(_status(s) for s in ss).items())),
                "p50_ms": _pct(durs, 50),
                "p95_ms": _pct(durs, 95),
            }
        calls: dict = defaultdict(Counter)
        for s in sel:
            if s.service != "gateway":
                continue
            callee = _callee(s)
            if callee is None:
                continue
            calls[callee]["spans"] += 1
            if s.status_code in ("2", "STATUS_CODE_ERROR"):
                calls[callee]["error_status"] += 1
            st = _status(s)
            if st:
                calls[callee][f"http_{st}"] += 1
            if "exception.type" in s.attributes or "error.type" in s.attributes:
                calls[callee][f"err_{s.attributes.get('error.type', 'exception')}"] += 1
        attempts = Counter(
            int(s.attributes["llm.attempts"])
            for s in sel
            if s.service == "gateway" and s.name == "llm.call" and "llm.attempts" in s.attributes
        )
        decisions = Counter(
            str(s.attributes.get("gateway.decision"))
            for s in sel
            if s.service == "gateway" and s.name == SERVER_NAMES["gateway"]
        )
        verdicts = Counter(
            str(s.attributes.get("checker.verdict"))
            for s in sel
            if s.service == "checker" and s.name == SERVER_NAMES["checker"]
        )
        out[name] = {
            "server_spans": servers,
            "gateway_client_calls": {k: dict(sorted(v.items())) for k, v in sorted(calls.items())},
            "llm_attempts": dict(sorted(attempts.items())),
            "gateway_decision": dict(sorted(decisions.items())),
            "checker_verdict_spans": dict(sorted(verdicts.items())),
        }
    return out


def metric_view(run_dir: Path, ws: dict) -> dict:
    responses = json.loads(gzip.decompress((run_dir / "metrics.json.gz").read_bytes()))
    series: dict[str, list] = defaultdict(list)
    for r in responses:
        for item in r["data"]["result"]:
            key = json.dumps(item["metric"], sort_keys=True)
            series[key].extend((float(t), float(v)) for t, v in item["values"])
    out: dict = {}
    for name, w in ws.items():
        req: Counter = Counter()
        verdicts: Counter = Counter()
        up: dict = {}
        for key, samples in series.items():
            m = json.loads(key)
            pts = sorted(p for p in samples if _in(p[0], w))
            metric = m.get("__name__")
            if metric == "up":
                up[m.get("job")] = {
                    "samples": len(pts),
                    "zero": sum(1 for _, v in pts if v == 0.0),
                }
            if len(pts) < 2:
                continue
            inc = sum(max(0.0, b[1] - a[1]) for a, b in itertools.pairwise(pts))
            if metric == "http_server_requests_total":
                req[(m["service"], m["status"])] += inc
            elif metric == "checker_verdicts_total":
                verdicts[m["verdict"]] += inc
        dur = w[1] - w[0]
        by_svc: dict = defaultdict(dict)
        for (svc, status), v in sorted(req.items()):
            by_svc[svc][status] = round(v / dur, 2)
        out[name] = {
            "requests_rps_by_status": dict(by_svc),
            "checker_verdicts_rps": {k: round(v / dur, 2) for k, v in sorted(verdicts.items())},
            "up": dict(sorted(up.items())),
        }
    return out


def docker_view(run_dir: Path, ws: dict) -> dict:
    with (run_dir / "docker_stats.csv").open() as f:
        rows = list(csv.DictReader(f))
    out: dict = {}
    for name, w in ws.items():
        sel = [r for r in rows if _in(float(r["ts"]), w)]
        per: dict = {}
        for c in sorted({r["container"] for r in sel}):
            rs = [r for r in sel if r["container"] == c]
            cpu = [float(r["cpu_pct"]) for r in rs if r["cpu_pct"]]
            per[c.removeprefix("blastradius-").removesuffix("-1")] = {
                "states": dict(Counter(r["state"] for r in rs)),
                "cpu_mean": round(statistics.fmean(cpu), 1) if cpu else None,
                "cpu_max": round(max(cpu), 1) if cpu else None,
            }
        out[name] = per
    return out


def check(run_dir: Path) -> dict:
    gt = json.loads((run_dir / "ground_truth.json").read_text())
    manifest = json.loads((run_dir / "manifest.json").read_text())
    ws = windows(gt, manifest["phases"]["export_end"])
    return {
        "run_id": gt["run_id"],
        "fault_id": gt["fault_id"],
        "injection_verified": gt["injection_verified"],
        "timing": {
            "inject_issued": gt["inject_issued_at"],
            "inject_confirmed": gt["inject_confirmed_at"],
            "revert_issued": gt["revert_issued_at"],
            "revert_confirmed": gt["revert_confirmed_at"],
            "revert_s": round(_ts(gt["revert_confirmed_at"]) - _ts(gt["revert_issued_at"]), 3),
        },
        "manifest_checks": manifest.get("checks"),
        "trace_completeness": manifest.get("trace_completeness"),
        "flags": manifest.get("flags"),
        "client": client_view(run_dir, ws),
        "traces": trace_view(run_dir, ws),
        "metrics": metric_view(run_dir, ws),
        "docker": docker_view(run_dir, ws),
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.debug_check")
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    from blastradius.scripts.expectations import checks

    result = check(args.run_dir)
    result["expectations"] = checks(result)
    result["expectations_failed"] = [c["check"] for c in result["expectations"] if not c["ok"]]
    print(json.dumps(result, indent=1, default=str))


if __name__ == "__main__":
    main()
