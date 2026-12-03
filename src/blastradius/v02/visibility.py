"""Fault visibility check on v0.2 debug runs (D-178), before any method runs on
v0.2 data.

For each run it asks: did the fault move at least one raw signal that the
methods receive? It reads the full view at the primary cut (incident + 120 s),
the same files the methods get (D-163), and computes signals of six kinds:
errors, latency, block rate, CPU, anon memory and queue depth, plus presence and
the load generator's view. Ground truth is used only for the condition label;
the windows come from the incident time, as for the methods.

A signal is visible when its mean over the fault window differs from the
baseline mean by more than max(3 standard errors of that difference, a floor),
with the SE from the baseline's 10 s bin SD and the bin counts, or when it
appears or disappears. The thresholds are checks for the harness, not method
parameters. A fault with no visible signal is reported: per D-178 the evidence
is fixed, not the fault.

  python -m blastradius.v02.visibility recordings/v02/debug [more roots] [--out FILE]
"""

from __future__ import annotations

import argparse
import bisect
import itertools
import json
import math
import statistics
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from blastradius.rca.recording import FULL, View, load_ground_truth, load_incident_time, load_view
from blastradius.v02 import topology

BIN_S = 10.0
BASELINE = (-105.0, -5.0)  # relative to the incident time (D-140)
FAULT = (0.0, 120.0)
SD_K = 3.0
MIN_EVENTS = 5

KINDS = ("errors", "latency", "block_rate", "cpu", "anon_memory", "queue_depth", "presence",
         "client")  # fmt: skip
# signal kind -> floor (absolute, or relative to the baseline mean when negative)
FLOORS = {
    "errors": 0.02,
    "block_rate": 0.01,
    "latency": -0.05,  # 5% of the baseline value, at least 1 ms (below)
    "cpu": 5.0,
    "anon_memory": 0.02,
    "queue_depth": 5.0,
    "presence": 0.2,
    "client": 0.02,
}
LATENCY_FLOOR_S = 0.001
# Fault-window means reported for every run, visible or not.
KEY_SIGNALS = ("calls->checker.error_share",)

Signal = Callable[["Index", float, float], float | None]


def _share(items: list, pred) -> float | None:
    return sum(1 for x in items if pred(x)) / len(items) if len(items) >= MIN_EVENTS else None


def _pct(values: list[float], q: float) -> float | None:
    if len(values) < MIN_EVENTS:
        return None
    vs = sorted(values)
    return vs[min(len(vs) - 1, math.ceil(q * len(vs)) - 1)]


def _status(attrs: dict) -> int | None:
    raw = attrs.get("http.response.status_code", attrs.get("http.status_code"))
    return int(raw) if isinstance(raw, int | str) and str(raw).isdigit() else None


class Index:
    """The view sorted for window lookups (signals x bins would rescan otherwise)."""

    def __init__(self, view: View) -> None:
        server: dict[str, list] = defaultdict(list)
        client: dict[str, list] = defaultdict(list)
        for sp in view.spans:
            if sp.kind == "server":
                server[sp.service].append(sp)
            elif sp.kind == "client":
                callee = topology.client_target(sp.attributes)
                if callee is not None:
                    client[callee].append(sp)
        self._server = {k: self._sorted(v, "end") for k, v in server.items()}
        self._client = {k: self._sorted(v, "end") for k, v in client.items()}
        self._requests = self._sorted(list(view.requests), "visible_ts")
        docker: dict[str, list] = defaultdict(list)
        for d in view.docker or ():
            c = topology.container_component(d.container)
            if c is not None:
                docker[c].append(d)
        self._docker = {k: self._sorted(v, "ts") for k, v in docker.items()}
        self.series: dict[str, list] = defaultdict(list)
        for se in view.series:
            self.series[se.name].append(se)

    @staticmethod
    def _sorted(items: list, attr: str) -> tuple[list, list[float]]:
        items = sorted(items, key=lambda x: getattr(x, attr))
        return items, [getattr(x, attr) for x in items]

    @staticmethod
    def _window(pair: tuple[list, list[float]] | None, t0: float, t1: float) -> list:
        if pair is None:
            return []
        items, keys = pair
        return items[bisect.bisect_left(keys, t0) : bisect.bisect_left(keys, t1)]

    def server(self, service: str, t0: float, t1: float) -> list:
        return self._window(self._server.get(service), t0, t1)

    def client_to(self, callee: str, t0: float, t1: float) -> list:
        return self._window(self._client.get(callee), t0, t1)

    def requests(self, t0: float, t1: float) -> list:
        return self._window(self._requests, t0, t1)

    def docker(self, component: str, t0: float, t1: float) -> list:
        return self._window(self._docker.get(component), t0, t1)


def _is_error(span) -> bool:
    return span.status == "error" or (_status(span.attributes) or 0) >= 500


def _counter_increase(ix: Index, name: str, t0: float, t1: float) -> dict:
    """Increase of a counter in [t0, t1) per label set."""
    out: dict[tuple, float] = defaultdict(float)
    for se in ix.series.get(name, []):
        pts = [v for t, v in se.samples if t0 <= t < t1]
        inc = sum(max(0.0, b - a) for a, b in itertools.pairwise(pts))
        out[tuple(sorted(se.labels.items()))] += inc
    return out


def _gauge_mean(ix: Index, name: str, t0: float, t1: float) -> float | None:
    vals = [v for se in ix.series.get(name, []) for t, v in se.samples if t0 <= t < t1]
    return statistics.fmean(vals) if vals else None


def signals() -> dict[str, tuple[str, Signal]]:
    """name -> (kind, function(view, t0, t1))."""
    out: dict[str, tuple[str, Signal]] = {}
    for svc in topology.TRACED:
        out[f"{svc}.error_share"] = ("errors", lambda v, a, b, s=svc: _share(
            v.server(s, a, b), _is_error))  # fmt: skip
        out[f"{svc}.latency_p50"] = ("latency", lambda v, a, b, s=svc: _pct(
            [x.end - x.start for x in v.server(s, a, b)], 0.5))  # fmt: skip
        out[f"{svc}.latency_p95"] = ("latency", lambda v, a, b, s=svc: _pct(
            [x.end - x.start for x in v.server(s, a, b)], 0.95))  # fmt: skip
        out[f"{svc}.served_rate"] = ("presence", lambda v, a, b, s=svc: len(
            v.server(s, a, b)) / (b - a))  # fmt: skip
    for callee in ("redis", "checker", "retriever", "mock_llm"):
        out[f"calls->{callee}.error_share"] = ("errors", lambda v, a, b, c=callee: _share(
            v.client_to(c, a, b), _is_error))  # fmt: skip
        out[f"calls->{callee}.latency_p95"] = ("latency", lambda v, a, b, c=callee: _pct(
            [x.end - x.start for x in v.client_to(c, a, b)], 0.95))  # fmt: skip
    out["checker.block_share"] = (
        "block_rate",
        lambda v, a, b: _share(
            v.server("checker", a, b), lambda x: x.attributes.get("checker.verdict") == "block"
        ),
    )
    out["checker.degraded_share"] = (
        "block_rate",
        lambda v, a, b: _share(
            v.server("checker", a, b), lambda x: x.attributes.get("checker.degraded") is True
        ),
    )
    out["gateway.blocked_share"] = (
        "block_rate",
        lambda v, a, b: _share(
            v.server("gateway", a, b), lambda x: x.attributes.get("gateway.decision") == "blocked"
        ),
    )

    def metric_block(v, a, b):
        inc = _counter_increase(v, "checker_verdicts_total", a, b)
        total = sum(inc.values())
        block = sum(n for k, n in inc.items() if ("verdict", "block") in k)
        return block / total if total >= MIN_EVENTS else None

    out["checker.m_block_share"] = ("block_rate", metric_block)
    out["worker.queue_pending"] = ("queue_depth", lambda v, a, b: _gauge_mean(
        v, "worker_queue_pending", a, b))  # fmt: skip
    out["worker.queue_oldest_age_s"] = ("queue_depth", lambda v, a, b: _gauge_mean(
        v, "worker_queue_oldest_pending_age_seconds", a, b))  # fmt: skip

    def worker_failed(v, a, b):
        inc = _counter_increase(v, "worker_messages_total", a, b)
        total = sum(inc.values())
        failed = sum(n for k, n in inc.items() if ("result", "failed") in k)
        return failed / total if total >= MIN_EVENTS else None

    out["worker.failed_share"] = ("queue_depth", worker_failed)
    for c in topology.COMPONENTS:
        out[f"{c}.cpu"] = ("cpu", lambda v, a, b, c=c: _docker(v, c, a, b, "cpu"))
        out[f"{c}.anon_mem_frac"] = ("anon_memory", lambda v, a, b, c=c: _docker(
            v, c, a, b, "anon"))  # fmt: skip
        out[f"{c}.running"] = ("presence", lambda v, a, b, c=c: _docker(v, c, a, b, "running"))
    out["client.5xx_share"] = (
        "client",
        lambda v, a, b: _share(
            v.requests(a, b), lambda r: r.status.isdigit() and int(r.status) >= 500
        ),
    )
    out["client.403_share"] = (
        "client",
        lambda v, a, b: _share(v.requests(a, b), lambda r: r.status == "403"),
    )
    out["client.latency_p95"] = (
        "latency",
        lambda v, a, b: _pct(
            [r.latency_ms / 1000 for r in v.requests(a, b) if r.latency_ms is not None], 0.95
        ),
    )
    return out


def _docker(ix: Index, component: str, t0: float, t1: float, what: str) -> float | None:
    rows = ix.docker(component, t0, t1)
    if not rows:
        return None
    running = [d for d in rows if d.state == "running"]
    if what == "running":
        return len(running) / len(rows)
    if what == "cpu":
        vals = [d.cpu_pct for d in running if d.cpu_pct is not None]
        return statistics.fmean(vals) if vals else None
    vals = [d.mem_anon_bytes / d.mem_limit_bytes for d in running
            if d.mem_anon_bytes is not None and d.mem_limit_bytes]  # fmt: skip
    return max(vals) if vals else None


def _bins(t0: float, t1: float) -> list[tuple[float, float]]:
    n = int((t1 - t0) // BIN_S)
    return [(t0 + i * BIN_S, t0 + (i + 1) * BIN_S) for i in range(n)]


def judge(kind: str, base_bins: list[float | None], fault_bins: list[float | None]) -> dict:
    base = [x for x in base_bins if x is not None]
    fault = [x for x in fault_bins if x is not None]
    if not base and not fault:
        return {"visible": False, "why": "no data"}
    if not base or not fault:
        return {"visible": True, "why": "appears" if fault else "disappears",
                "baseline": statistics.fmean(base) if base else None,
                "fault": statistics.fmean(fault) if fault else None}  # fmt: skip
    mb, mf = statistics.fmean(base), statistics.fmean(fault)
    sd = statistics.stdev(base) if len(base) >= 2 else 0.0
    floor = FLOORS[kind]
    if floor < 0:
        floor = max(LATENCY_FLOOR_S, -floor * abs(mb))
    # Difference of two window means: its SE is sd x sqrt(1/nb + 1/nf).
    limit = max(SD_K * sd * math.sqrt(1 / len(base) + 1 / len(fault)), floor)
    return {"visible": abs(mf - mb) > limit, "baseline": mb, "fault": mf,
            "limit": limit}  # fmt: skip


def check_run(run_dir: Path) -> dict:
    view = load_view(run_dir, FULL)
    incident = load_incident_time(run_dir)
    gt = load_ground_truth(run_dir)  # condition label only
    b0, b1 = incident + BASELINE[0], incident + BASELINE[1]
    if view.settle_end is not None:
        b0 = max(b0, view.settle_end)
    base_bins, fault_bins = _bins(b0, b1), _bins(incident + FAULT[0], incident + FAULT[1])
    ix = Index(view)
    visible: dict[str, dict] = {}
    for name, (kind, fn) in signals().items():
        verdict = judge(kind, [fn(ix, a, b) for a, b in base_bins],
                        [fn(ix, a, b) for a, b in fault_bins])  # fmt: skip
        if verdict["visible"]:
            visible[name] = {"kind": kind, **verdict}
    kinds = sorted({v["kind"] for v in visible.values()})
    # Reported whether visible or not: the G15 log of D-177 item 1.
    key = {}
    for name in KEY_SIGNALS:
        _, fn = signals()[name]
        vals = [x for x in (fn(ix, a, b) for a, b in fault_bins) if x is not None]
        key[name] = statistics.fmean(vals) if vals else None
    return {
        "key_values": key,
        "run_id": gt["run_id"],
        "fault_name": gt["fault_name"],
        "component": gt["component"],
        "is_control": gt["fault_id"] == "none",
        "visible_signals": visible,
        "visible_kinds": kinds,
        "any_visible": bool(visible),
    }


def report(results: list[dict]) -> dict:
    """Faults (not controls) with no visible signal are listed under not_visible.
    Controls are listed with what moved, as a check of the thresholds (a decoy is
    meant to move something)."""
    faults = [r for r in results if not r["is_control"]]
    return {
        "runs": results,
        "not_visible": sorted(r["fault_name"] for r in faults if not r["any_visible"]),
        "by_fault": {r["fault_name"]: r["visible_kinds"] for r in faults},
        "controls": {r["fault_name"]: r["visible_kinds"] for r in results if r["is_control"]},
    }


def check_roots(roots: list[Path]) -> dict:
    results = []
    for root in roots:
        for line in (root / "runs.jsonl").read_text().splitlines():
            rec = json.loads(line)
            if "run_id" in rec and "reset_failed" not in rec:
                results.append(check_run(root / rec["run_id"]))
    return report(results)


def main() -> None:
    p = argparse.ArgumentParser(prog="blastradius.v02.visibility")
    p.add_argument("roots", type=Path, nargs="+")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()
    text = json.dumps(check_roots(args.roots), indent=1, default=str)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
