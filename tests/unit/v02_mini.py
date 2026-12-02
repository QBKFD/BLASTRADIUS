"""Mini v0.2 recordings for unit tests (no server): 5 rps for 330 s with gateway,
checker, retriever spans, a redis client span, worker queue metrics and container
stats with anon memory."""

from __future__ import annotations

import csv
import gzip
import io
import json
import random
from pathlib import Path

from blastradius.injector.ground_truth import utc_iso
from blastradius.loadgen.runner import RequestRecord, write_records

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
    if run.exists():
        return run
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
        rt = _span(tid, f"{i:015x}c", 2, t + 0.002, 0.003 + rng.uniform(0, 0.001), {})
        rd = _span(tid, f"{i:015x}d", 3, t + 0.0005, 0.0004,
                   {"db.system": "redis", "net.peer.port": 16379})  # fmt: skip
        g15 = fault == "g15" and active and rng.random() < 0.7
        cc = _span(
            tid,
            f"{i:015x}e",
            3,
            t + 0.001,
            0.02 if g15 else 0.007,
            {"url.full": "http://toxiproxy:18001/classify"},
            status=2 if g15 else 0,
        )
        rs = [{"resource": {"attributes": [_attr("service.name", "gateway")]},
               "scopeSpans": [{"spans": [gw, rd, cc]}]},
              {"resource": {"attributes": [_attr("service.name", "checker")]},
               "scopeSpans": [{"spans": [ck]}]},
              {"resource": {"attributes": [_attr("service.name", "retriever")]},
               "scopeSpans": [{"spans": [rt]}]}]  # fmt: skip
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
    coach = {"units": {"coach-backend.service": {"ActiveState": "active"}}, "error": None}
    manifest = {"phases": {"settle_end": T0 + 30}, "loadgen_timeout_s": 10.0,
                "reset": {"coach": coach},
                "checks": {"post_run": {"clean": True, "coach": coach}}}  # fmt: skip
    (run / "manifest.json").write_text(json.dumps(manifest))
    names = {"none": ("none", "control_plain"), "block_drop": ("G09", "retriever_empty_index"),
             "memory": ("G14", "worker_memory_pressure"), "queue": ("G13", "worker_crash"),
             "invisible": ("G01", "llm_partial_503_5pct"),
             "g15": ("G15", "gateway_checker_timeout_12ms")}  # fmt: skip
    fid, fname = names[fault]
    gt = {"run_id": name, "fault_id": "none" if fid == "none" else fid, "fault_name": fname,
          "component": "x", "fault_type": "x"}  # fmt: skip
    (run / "ground_truth.json").write_text(json.dumps(gt))
    return run
