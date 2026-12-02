"""Fault visibility check (D-178) and the evidence the methods get: block rate
and queue depth. Mini v0.2 recordings written here; no server."""

from __future__ import annotations

import csv
import gzip
import io
import json
import random
from pathlib import Path

from blastradius.injector.ground_truth import utc_iso
from blastradius.loadgen.runner import RequestRecord, write_records
from blastradius.rca import llm_method
from blastradius.rca.features import Evidence
from blastradius.rca.recording import FULL, Series, View, load_incident_time, load_view
from blastradius.v02 import visibility as vis

T0 = 1_800_000_000.0
INCIDENT = T0 + 200.0
END = T0 + 330.0
MIB = 2**20


def _attr(k, v):
    if isinstance(v, bool):
        return {"key": k, "value": {"boolValue": v}}
    if isinstance(v, int):
        return {"key": k, "value": {"intValue": str(v)}}
    if isinstance(v, float):
        return {"key": k, "value": {"doubleValue": v}}
    return {"key": k, "value": {"stringValue": v}}


def _span(tid, sid, kind, start, dur, attrs, status=0):
    return {"traceId": tid, "spanId": sid, "kind": kind, "name": "x",
            "startTimeUnixNano": str(int(start * 1e9)),
            "endTimeUnixNano": str(int((start + dur) * 1e9)),
            "status": {"code": status},
            "attributes": [_attr(k, v) for k, v in attrs.items()]}  # fmt: skip


def write_run(root: Path, name: str, fault: str = "none", seed: int = 1) -> Path:
    """5 rps for 330 s. fault: none, block_drop (G09-like), memory (G14-like),
    queue (worker stall), invisible (injected, nothing changes)."""
    rng = random.Random(seed)
    run = root / name
    run.mkdir(parents=True)
    lines, records = [], []
    t, i = T0, 0
    while t < END:
        t += rng.expovariate(5.0)
        active = INCIDENT <= t < INCIDENT + 120
        tid = f"{i:032x}"
        malicious = rng.random() < 0.1
        block = malicious and not (fault == "block_drop" and active)
        gw = _span(tid, f"{i:015x}a", 2, t, 0.30 + rng.uniform(0, 0.02),
                   {"gateway.decision": "blocked" if block else "allowed",
                    "http.response.status_code": 403 if block else 200})  # fmt: skip
        ck = _span(
            tid,
            f"{i:015x}b",
            2,
            t + 0.001,
            0.006 + rng.uniform(0, 0.001),
            {"checker.verdict": "block" if block else "allow", "checker.degraded": False},
        )
        rs = [{"resource": {"attributes": [_attr("service.name", "gateway")]},
               "scopeSpans": [{"spans": [gw]}]},
              {"resource": {"attributes": [_attr("service.name", "checker")]},
               "scopeSpans": [{"spans": [ck]}]}]  # fmt: skip
        lines.append(json.dumps({"result": {"resourceSpans": rs}}))
        records.append(RequestRecord(tid[:16], t, t, 300.0, "403" if block else "200", "c",
                                     "p", "malicious" if malicious else "benign"))  # fmt: skip
        i += 1
    (run / "traces.jsonl.gz").write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
    write_records(records, run / "requests.csv.gz")
    pending = []
    ts = T0
    while ts < END:
        active = INCIDENT <= ts < INCIDENT + 120
        q = (ts - INCIDENT) * 0.5 if (fault == "queue" and active) else rng.uniform(0, 2)
        pending.append([round(ts, 3), repr(float(q))])
        ts += 5.0
    metrics = {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": {"__name__": "worker_queue_pending", "job": "worker"}, "values": pending},
        {"metric": {"__name__": "worker_queue_pending", "job": "gateway"}, "values": pending},
    ]}}  # fmt: skip
    (run / "metrics.json.gz").write_bytes(gzip.compress(json.dumps(metrics).encode()))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts", "container", "state", "cpu_pct", "mem_bytes", "mem_limit_bytes",
                "mem_anon_bytes"])  # fmt: skip
    ts = T0
    while ts < END:
        active = INCIDENT <= ts < INCIDENT + 120
        for c, limit in (("gateway", 256), ("checker", 256), ("worker", 192)):
            anon = 0.95 if (fault == "memory" and c == "worker" and active) else 0.3
            anon += rng.uniform(-0.005, 0.005)
            w.writerow([f"{ts:.3f}", f"blastradius-{c}-1", "running",
                        f"{10 + rng.uniform(-1, 1):.2f}", int(0.9 * limit * MIB), limit * MIB,
                        int(anon * limit * MIB)])  # fmt: skip
        ts += 2.0
    (run / "docker_stats.csv").write_text(buf.getvalue())
    (run / "host_vmstat.csv").write_text("ts,st\n" + f"{T0},0\n")
    (run / "incident.json").write_text(json.dumps({"incident_time": utc_iso(INCIDENT)}))
    (run / "manifest.json").write_text(json.dumps({"phases": {"settle_end": T0 + 30},
                                                   "loadgen_timeout_s": 10.0}))  # fmt: skip
    names = {"none": ("none", "control_plain"), "block_drop": ("G09", "retriever_empty_index"),
             "memory": ("G14", "worker_memory_pressure"), "queue": ("G13", "worker_crash"),
             "invisible": ("G01", "llm_partial_503_5pct")}  # fmt: skip
    fid, fname = names[fault]
    gt = {"run_id": name, "fault_id": "none" if fid == "none" else fid, "fault_name": fname,
          "component": "x", "fault_type": "x"}  # fmt: skip
    (run / "ground_truth.json").write_text(json.dumps(gt))
    return run


def test_judge_rules() -> None:
    assert vis.judge("errors", [0.0] * 5, [0.1] * 5)["visible"]
    assert not vis.judge("errors", [0.0] * 5, [0.01] * 5)["visible"]  # under the floor
    assert not vis.judge("cpu", [10, 30, 10, 30, 10], [25] * 5)["visible"]  # within 3 SE
    assert vis.judge("presence", [1.0] * 5, [None] * 5)["why"] == "disappears"
    assert vis.judge("queue_depth", [None] * 5, [9.0] * 5)["why"] == "appears"
    assert vis.judge("latency", [0.100] * 5, [0.104] * 5)["visible"] is False
    assert vis.judge("latency", [0.100] * 5, [0.110] * 5)["visible"] is True


def test_visible_faults_and_the_invisible_one_is_reported(tmp_path: Path) -> None:
    kinds = ("none", "block_drop", "memory", "queue", "invisible")
    runs = {f: write_run(tmp_path, f"r_{f}", f, seed=k) for k, f in enumerate(kinds)}
    results = {f: vis.check_run(r) for f, r in runs.items()}
    assert "checker.block_share" in results["block_drop"]["visible_signals"]
    assert "block_rate" in results["block_drop"]["visible_kinds"]
    assert results["memory"]["visible_kinds"] == ["anon_memory"]
    assert "worker.queue_pending" in results["queue"]["visible_signals"]
    assert not results["invisible"]["any_visible"]
    assert not results["none"]["any_visible"]  # no false signal on a plain control
    rep = vis.report(list(results.values()))
    assert rep["not_visible"] == ["llm_partial_503_5pct"]
    assert rep["controls"] == {"control_plain": []}


def test_check_roots_reads_runs_jsonl(tmp_path: Path) -> None:
    write_run(tmp_path, "r_a", "block_drop")
    (tmp_path / "runs.jsonl").write_text(
        json.dumps({"reset_failed": "r_x"})
        + "\n"
        + json.dumps({"run_id": "r_a", "index": 0})
        + "\n"
    )
    rep = vis.check_roots([tmp_path])
    assert rep["by_fault"] == {"retriever_empty_index": ["block_rate", "client"]}


# --- evidence the methods get ---------------------------------------------


def test_queue_gauge_is_a_feature_and_v01_gauges_are_not(tmp_path: Path) -> None:
    run = write_run(tmp_path, "r_q", "queue")
    ev = Evidence(load_view(run, FULL))
    inc = load_incident_time(run)
    before = ev.features("gateway", inc - 100, inc - 5)
    during = ev.features("gateway", inc, inc + 115)
    assert "m_gauge:worker_queue_pending" in during
    assert during["m_gauge:worker_queue_pending"] > before["m_gauge:worker_queue_pending"] + 5
    view = View("full", 10.0, (), (Series("http_server_in_flight_requests", {"job": "gateway"},
                                          ((1.0, 3.0),)),), (), None, None)  # fmt: skip
    assert not any(k.startswith("m_gauge:") for k in Evidence(view).features("gateway", 0, 5))


def test_block_rate_is_in_the_evidence_and_the_llm_summary(tmp_path: Path) -> None:
    run = write_run(tmp_path, "r_b", "block_drop")
    view = load_view(run, FULL)
    inc = load_incident_time(run)
    ev = Evidence(view)
    feats = ev.features("checker", inc - 100, inc - 5)
    assert feats["attr:checker.verdict=block"] > 0.03
    assert "attr:gateway.decision=blocked" in ev.features("gateway", inc - 100, inc - 5)
    for variant in llm_method.VARIANTS:
        text = llm_method.build_summary(view, inc, variant=variant).text
        assert "attr:checker.verdict=block" in text, variant
        assert "attr:gateway.decision=blocked" in text, variant
        assert "m_gauge:worker_queue_pending" in text, variant
