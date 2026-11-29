"""Synthetic recordings for tests (D-135).

Simulates the toy system at the request level and writes a run directory in the
PLAN.md layout: traces as Jaeger api_v3 OTLP JSON, Prometheus query_range JSON,
docker stats, vmstat, the loadgen log, incident time, ground truth, injector log
and manifest.

Fault effects follow the expected symptoms in FAULTS.md, which are hypotheses
written before any run. Tests on these recordings check that the code does what
it is meant to do; they say nothing about accuracy on the real system. Span names
and attributes follow what the real services emit (checked against the
instrumented gateway in tests).
"""

from __future__ import annotations

import bisect
import csv
import gzip
import heapq
import io
import json
import math
import random
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from blastradius.common.metrics import DURATION_BUCKETS
from blastradius.injector.faults import catalog
from blastradius.injector.ground_truth import GroundTruth, utc_iso
from blastradius.loadgen.runner import CLIENT_TIMEOUT_S, RequestRecord, write_records

CONTAINERS_MEM_MB = {
    "gateway": 256,
    "checker": 256,
    "mock_llm": 256,
    "redis": 128,
    "toxiproxy": 64,
    "jaeger": 768,
    "prometheus": 512,
    "loadgen": 256,
}
VMSTAT_COLUMNS = ("r", "b", "swpd", "free", "buff", "cache", "si", "so", "bi", "bo", "in", "cs")
VMSTAT_COLUMNS += ("us", "sy", "id", "wa", "st")
CHECKER_TIMEOUT_S = 1.0
LLM_MAX_RETRIES = 2
RETRY_AFTER_S = 1.0
FAULT_IDS = ("F1", "F2", "F3", "F4", "F5", "F6")
METRICS_WINDOW_S = 300.0  # range selector width per exported query
TRACE_COMPLETENESS_MIN = 0.99
CONTROL = "none"


@dataclass(frozen=True)
class SynthConfig:
    fault_id: str  # F1 to F6, or "none" for a control run
    seed: int = 0
    rate_rps: float = 5.0
    settle_s: float = 30.0
    baseline_s: float = 120.0
    baseline_jitter_s: float = 30.0
    fault_s: float = 120.0
    recovery_s: float = 60.0
    t0: float = 1_798_761_600.0  # 2027-01-01T00:00:00Z
    scrape_s: float = 5.0
    docker_s: float = 2.0
    malicious_share: float = 0.05
    f3_share: float = 0.30  # token bucket rate as a share of the normal mock_llm rate


@dataclass
class _Timeline:
    issue: float
    confirm: float
    revert_issue: float
    revert_confirm: float
    effect: tuple[float, float]
    end: float


@dataclass
class _Req:
    idx: int
    t: float
    rid: str
    client: str
    prompt_id: str
    malicious: bool
    spans: list = field(default_factory=list)  # (service, span dict)
    status: int = 0
    end: float = 0.0
    llm_start: float | None = None
    llm_attempts: list = field(default_factory=list)  # (sent, start, end, status)
    gw_start: float = 0.0
    gw_id: str = ""
    decision: str = ""
    cursor: float = 0.0


class _Sim:
    def __init__(self, cfg: SynthConfig) -> None:
        if cfg.fault_id not in (*FAULT_IDS, CONTROL):
            raise ValueError(f"unknown fault {cfg.fault_id}")
        self.cfg = cfg
        self.rng = random.Random(f"synth:{cfg.seed}:{cfg.fault_id}")
        self.fault = cfg.fault_id
        self.tl = self._timeline()
        # Mild run-to-run variation of service speed.
        self.speed = math.exp(self.rng.gauss(0.0, 0.05))
        self.instance = {(svc, 0): self._hex(32) for svc in ("gateway", "checker", "mock_llm")} | {
            ("checker", 1): self._hex(32)
        }
        self.restart_at = self.tl.revert_issue + 2.0 if self.fault == "F5" else math.inf
        self.bucket_rate = cfg.f3_share * cfg.rate_rps * (1 - cfg.malicious_share)

    # helpers

    def _hex(self, n: int) -> str:
        return "".join(self.rng.choice("0123456789abcdef") for _ in range(n))

    def _logn(self, median: float, sigma: float) -> float:
        return median * math.exp(self.rng.gauss(0.0, sigma))

    def _timeline(self) -> _Timeline:
        c = self.cfg
        issue = c.t0 + c.settle_s + c.baseline_s + self.rng.uniform(0.0, c.baseline_jitter_s)
        confirm_delay = {"F2": 0.6, "F4": 0.3, "F5": 0.3}.get(self.fault, 0.12)
        confirm = issue + confirm_delay
        revert_issue = confirm + c.fault_s
        revert_confirm = revert_issue + (2.5 if self.fault in ("F2", "F5") else 0.15)
        effect = (issue + 0.05, revert_confirm) if self.fault != CONTROL else (math.inf, math.inf)
        return _Timeline(
            issue, confirm, revert_issue, revert_confirm, effect, revert_confirm + c.recovery_s
        )

    def active(self, t: float) -> bool:
        return self.tl.effect[0] <= t < self.tl.effect[1]

    def down(self, component: str, t: float) -> bool:
        if component == "redis" and self.fault == "F2":
            return self.active(t)
        if component == "checker" and self.fault == "F5":
            return self.tl.effect[0] <= t < self.restart_at
        return False

    def epoch(self, svc: str, t: float) -> int:
        return 1 if svc == "checker" and t >= self.restart_at else 0

    def span(
        self,
        req: _Req,
        service: str,
        name: str,
        kind: int,
        start: float,
        end: float,
        attrs: dict,
        parent: str,
        error: bool = False,
        exception: str | None = None,
    ) -> str:
        sid = self._hex(16)
        sp = {
            "traceId": req.rid,
            "spanId": sid,
            "parentSpanId": parent,
            "name": name,
            "kind": kind,
            "startTimeUnixNano": str(int(start * 1e9)),
            "endTimeUnixNano": str(int(end * 1e9)),
            "attributes": [_attr(k, v) for k, v in attrs.items()],
            "status": {"code": 2, "message": exception or ""} if error else {},
        }
        if exception:
            sp["events"] = [
                {
                    "name": "exception",
                    "timeUnixNano": str(int(end * 1e9)),
                    "attributes": [_attr("exception.type", exception)],
                }
            ]
        req.spans.append((service, self.epoch(service, start), sp))
        return sid

    # simulation

    def run(self) -> list[_Req]:
        c = self.cfg
        reqs: list[_Req] = []
        t = c.t0
        i = 0
        while True:
            t += self.rng.expovariate(c.rate_rps)
            if t >= self.tl.end - 20.0:
                break
            reqs.append(
                _Req(
                    idx=i,
                    t=t,
                    rid=self._hex(32),
                    client=f"c{self.rng.randrange(50):02d}",
                    prompt_id=f"p{self.rng.randrange(2000):04d}",
                    malicious=self.rng.random() < c.malicious_share,
                )
            )
            i += 1
        self.events: dict[str, list] = defaultdict(list)  # job -> (t, route, status, dur)
        self.verdicts: list[tuple[float, str]] = []
        for r in reqs:
            self._front(r)
        self._llm(reqs)
        for r in reqs:
            self._finish(r)
        return reqs

    def _front(self, r: _Req) -> None:
        """gateway server span start, Redis, checker."""
        r.gw_start = r.t + 0.0004
        r.gw_id = self._hex(16)
        cur = r.gw_start + 0.0002
        # Redis
        if self.down("redis", cur):
            end = cur + self._logn(0.0008, 0.3)
            self.span(
                r,
                "gateway",
                "INCRBY EXPIRE",
                3,
                cur,
                end,
                _redis_attrs(),
                r.gw_id,
                error=True,
                exception="redis.exceptions.ConnectionError",
            )
            r.status, r.decision, r.cursor = 503, "error", end
            return
        end = cur + self._logn(0.0006, 0.3)
        self.span(r, "gateway", "INCRBY EXPIRE", 3, cur, end, _redis_attrs(), r.gw_id)
        cur = end + 0.0001
        # Checker
        url = "http://toxiproxy:18001/classify"
        if self.down("checker", cur):
            end = cur + self._logn(0.0015, 0.3)
            self.span(
                r,
                "gateway",
                "POST",
                3,
                cur,
                end,
                {"http.method": "POST", "http.url": url},
                r.gw_id,
                error=True,
                exception="httpx.RemoteProtocolError",
            )
            r.status, r.decision, r.cursor = 403, "blocked", end
            return
        srv_start = cur + 0.0004
        if self.fault == "F4" and self.active(cur):
            work = self._logn(0.005 * 4.0, 0.5)
        else:
            work = self._logn(0.005 * self.speed, 0.15)
        srv_end = srv_start + work
        blocked = r.malicious or (self.fault == "F6" and self.active(srv_start))
        verdict = "block" if blocked else "allow"
        # Client span first (its end and attributes are set below), then the server span.
        client_id = self.span(r, "gateway", "POST", 3, cur, cur, {}, r.gw_id)
        self.span(
            r,
            "checker",
            "POST /classify",
            2,
            srv_start,
            srv_end,
            {
                "http.method": "POST",
                "http.route": "/classify",
                "http.target": "/classify",
                "http.status_code": 200,
                "checker.verdict": verdict,
                "checker.score": round(self.rng.uniform(0, 0.3) + (1.0 if blocked else 0), 6),
            },
            client_id,
        )
        self.events["checker"].append((srv_end, "/classify", "200", work))
        self.verdicts.append((srv_end, verdict))
        _, _, client_span = r.spans[-2]
        if srv_end + 0.0004 - cur > CHECKER_TIMEOUT_S:
            end = cur + CHECKER_TIMEOUT_S
            client_span.update(
                endTimeUnixNano=str(int(end * 1e9)),
                attributes=[_attr("http.method", "POST"), _attr("http.url", url)],
                status={"code": 2, "message": "ReadTimeout"},
                events=[
                    {
                        "name": "exception",
                        "timeUnixNano": str(int(end * 1e9)),
                        "attributes": [_attr("exception.type", "httpx.ReadTimeout")],
                    }
                ],
            )
            r.status, r.decision, r.cursor = 403, "blocked", end
            return
        end = srv_end + 0.0004
        client_span.update(
            endTimeUnixNano=str(int(end * 1e9)),
            attributes=[
                _attr("http.method", "POST"),
                _attr("http.url", url),
                _attr("http.status_code", 200),
            ],
        )
        if blocked:
            r.status, r.decision, r.cursor = 403, "blocked", end
            return
        r.llm_start = end + 0.0001

    def _llm(self, reqs: list[_Req]) -> None:
        """mock_llm attempts in time order, so the F3 token bucket sees them in order."""
        heap = [(r.llm_start, r.idx, 0) for r in reqs if r.llm_start is not None]
        heapq.heapify(heap)
        tokens = capacity = max(1.0, self.bucket_rate)
        last = None
        while heap:
            t, idx, attempt = heapq.heappop(heap)
            r = reqs[idx]
            limited = self.fault == "F3" and self.active(t)
            if limited:
                if last is None or last < self.tl.effect[0]:
                    tokens, last = capacity, max(t, self.tl.effect[0])
                tokens = min(capacity, tokens + (t - last) * self.bucket_rate)
                last = t
            if self.fault == "F1" and self.active(t):
                status, dur = 503, self._logn(0.002, 0.3)
            elif limited and tokens < 1.0:
                status, dur = 429, self._logn(0.002, 0.3)
            else:
                if limited:
                    tokens -= 1.0
                status, dur = 200, self._logn(0.3 * self.speed, 0.5)
            start = t + 0.0004
            r.llm_attempts.append((t, start, start + dur, status))
            if status == 429 and attempt < LLM_MAX_RETRIES:
                heapq.heappush(heap, (start + dur + 0.0004 + RETRY_AFTER_S, idx, attempt + 1))

    def _finish(self, r: _Req) -> None:
        if r.llm_start is not None:
            llm_id = self._hex(16)
            last_end = r.llm_start
            for t, start, end, status in r.llm_attempts:
                client_end = end + 0.0004
                attrs = {
                    "http.method": "POST",
                    "http.url": "http://toxiproxy:18002/v1/messages",
                    "http.status_code": status,
                }
                cid = self.span(
                    r, "gateway", "POST", 3, t, client_end, attrs, llm_id, error=status >= 400
                )
                srv = {
                    "http.method": "POST",
                    "http.route": "/v1/messages",
                    "http.target": "/v1/messages",
                    "http.status_code": status,
                }
                if status == 200:
                    srv["llm.output_tokens"] = self.rng.randrange(20, 200)
                self.span(
                    r, "mock_llm", "POST /v1/messages", 2, start, end, srv, cid, status >= 500
                )
                self.events["mock_llm"].append((end, "/v1/messages", str(status), end - start))
                last_end = client_end
            final = r.llm_attempts[-1][3]
            r.status, r.decision = (200, "allowed") if final == 200 else (502, "error")
            llm_end = last_end + 0.0001
            sp = {
                "traceId": r.rid,
                "spanId": llm_id,
                "parentSpanId": r.gw_id,
                "name": "llm.call",
                "kind": 1,
                "startTimeUnixNano": str(int(r.llm_start * 1e9)),
                "endTimeUnixNano": str(int(llm_end * 1e9)),
                "attributes": [_attr("llm.attempts", len(r.llm_attempts))],
                "status": {"code": 2} if final != 200 else {},
            }
            r.spans.append(("gateway", 0, sp))
            r.cursor = llm_end
        gw_end = r.cursor + 0.0003
        gw = {
            "traceId": r.rid,
            "spanId": r.gw_id,
            "parentSpanId": "",
            "name": "POST /v1/chat",
            "kind": 2,
            "startTimeUnixNano": str(int(r.gw_start * 1e9)),
            "endTimeUnixNano": str(int(gw_end * 1e9)),
            "attributes": [
                _attr("http.method", "POST"),
                _attr("http.route", "/v1/chat"),
                _attr("http.target", "/v1/chat"),
                _attr("http.status_code", r.status),
                _attr("gateway.decision", r.decision),
            ],
            "status": {"code": 2} if r.status >= 500 else {},
        }
        r.spans.append(("gateway", 0, gw))
        self.events["gateway"].append((gw_end, "/v1/chat", str(r.status), gw_end - r.gw_start))
        r.end = gw_end + 0.0004


def _attr(key: str, value) -> dict:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _redis_attrs() -> dict:
    return {
        "db.system": "redis",
        "db.statement": "INCRBY ? ?\nEXPIRE ? ?",
        "db.redis.pipeline_length": 2,
        "net.peer.name": "toxiproxy",
        "net.peer.port": 16379,
    }


# writers


def _write_traces(sim: _Sim, reqs: list[_Req], path: Path) -> None:
    lines = []
    for r in reqs:
        by_res: dict[tuple, list] = defaultdict(list)
        for service, epoch, sp in r.spans:
            by_res[(service, epoch)].append(sp)
        resource_spans = [
            {
                "resource": {
                    "attributes": [
                        _attr("service.name", service),
                        _attr("service.instance.id", sim.instance[(service, epoch)]),
                    ]
                },
                "scopeSpans": [{"scope": {"name": "synthetic"}, "spans": spans}],
            }
            for (service, epoch), spans in sorted(by_res.items())
        ]
        lines.append(json.dumps({"result": {"resourceSpans": resource_spans}}))
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0))


def _write_metrics(sim: _Sim, path: Path) -> None:
    c = sim.cfg
    routes = {"gateway": "/v1/chat", "checker": "/classify", "mock_llm": "/v1/messages"}
    cpu_per_req = {"gateway": 0.0015, "checker": 0.005, "mock_llm": 0.0008}
    series: dict[tuple, list] = defaultdict(list)

    def add(name: str, labels: dict, ts: float, value: float) -> None:
        key = (name, tuple(sorted(labels.items())))
        series[key].append([round(ts, 3), repr(float(value))])

    for k, job in enumerate(routes):
        events = sorted(sim.events[job])
        verdicts = sorted(sim.verdicts) if job == "checker" else []
        base = {"job": job, "instance": f"{job}:{8000 + k}"}
        # Raw samples: each target has its own scrape offset plus a little jitter.
        s = c.t0 + 2.5 + 0.37 * k
        pos = vpos = 0
        epoch = -1
        while s < sim.tl.end:
            s_next = s + c.scrape_s
            s += sim.rng.uniform(-0.005, 0.005)
            if sim.down(job, s):
                add("up", base, s, 0)
                s = s_next
                continue
            e = sim.epoch(job, s)
            if e != epoch:  # process (re)start: counters from zero
                epoch = e
                start = sim.restart_at if e == 1 else c.t0
                counts: dict = defaultdict(int)
                buckets: dict = defaultdict(int)
                dur_sum = 0.0
                n_all = 0
                verdict_counts: dict = defaultdict(int)
                cpu = 0.0
                while pos < len(events) and events[pos][0] < start:
                    pos += 1
                while vpos < len(verdicts) and verdicts[vpos][0] < start:
                    vpos += 1
            while pos < len(events) and events[pos][0] <= s:
                _, route, status, dur = events[pos]
                counts[(route, status)] += 1
                for le in DURATION_BUCKETS:
                    if dur <= le:
                        buckets[(route, le)] += 1
                dur_sum += dur
                n_all += 1
                cpu += cpu_per_req[job]
                pos += 1
            while vpos < len(verdicts) and verdicts[vpos][0] <= s:
                verdict_counts[verdicts[vpos][1]] += 1
                vpos += 1
            add("up", base, s, 1)
            add("scrape_duration_seconds", base, s, 0.003)
            for (route, status), n in counts.items():
                add(
                    "http_server_requests_total",
                    base | {"service": job, "route": route, "status": status},
                    s,
                    n,
                )
            if n_all:
                lbl = base | {"service": job, "route": routes[job]}
                for le in DURATION_BUCKETS:
                    add(
                        "http_server_request_duration_seconds_bucket",
                        lbl | {"le": repr(le)},
                        s,
                        buckets[(routes[job], le)],
                    )
                add("http_server_request_duration_seconds_bucket", lbl | {"le": "+Inf"}, s, n_all)
                add("http_server_request_duration_seconds_sum", lbl, s, dur_sum)
                add("http_server_request_duration_seconds_count", lbl, s, n_all)
            for verdict, n in verdict_counts.items():
                add("checker_verdicts_total", base | {"verdict": verdict}, s, n)
            idle_cpu = 0.002 * (s - (sim.restart_at if epoch == 1 else c.t0))
            add("process_cpu_seconds_total", base, s, cpu + idle_cpu)
            add("process_resident_memory_bytes", base, s, 60e6 + sim.rng.gauss(0, 2e5))
            s = s_next
    # One instant query with a range selector per window (t - w, t], in time order
    # (RECORDING_FORMAT.md).
    payloads = []
    t = c.t0
    while t < sim.tl.end:
        lo, t = t, t + METRICS_WINDOW_S
        result = []
        for (name, labels), values in sorted(series.items()):
            vals = [v for v in values if lo < v[0] <= t]
            if vals:
                result.append({"metric": {"__name__": name, **dict(labels)}, "values": vals})
        payloads.append({"status": "success", "data": {"resultType": "matrix", "result": result}})
    path.write_bytes(gzip.compress(json.dumps(payloads).encode(), mtime=0))


def _write_docker(sim: _Sim, path: Path) -> None:
    c = sim.cfg
    per_req = {"gateway": 0.002, "checker": 0.0055, "mock_llm": 0.001, "redis": 0.0001}
    ends = {
        job: sorted(e[0] for e in sim.events[job]) for job in ("gateway", "checker", "mock_llm")
    }
    ends["redis"] = ends["gateway"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts", "container", "state", "cpu_pct", "mem_bytes", "mem_limit_bytes"])
    t = c.t0 + 1.0
    while t < sim.tl.end:
        for name, mem_mb in CONTAINERS_MEM_MB.items():
            if sim.down(name, t):  # stopped containers are listed, without usage
                w.writerow([f"{t:.3f}", f"blastradius-{name}-1", "exited", "", "", ""])
                continue
            cpu = 0.3 + abs(sim.rng.gauss(0, 0.2))
            if name in ends:
                n = bisect.bisect_right(ends[name], t) - bisect.bisect_right(
                    ends[name], t - c.docker_s
                )
                if name == "redis" and sim.fault == "F2":
                    n = 0
                cpu += 100.0 * n * per_req[name] / c.docker_s
            if name == "checker" and sim.fault == "F4" and sim.active(t):
                cpu = 99.0 + sim.rng.uniform(-1.5, 1.0)
            mem = mem_mb * 2**20 * 0.3 + sim.rng.gauss(0, 2e5)
            w.writerow(
                [
                    f"{t:.3f}",
                    f"blastradius-{name}-1",
                    "running",
                    f"{cpu:.2f}",
                    int(mem),
                    mem_mb * 2**20,
                ]
            )
        t += c.docker_s
    path.write_text(buf.getvalue())


def _write_vmstat(sim: _Sim, path: Path) -> None:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts", *VMSTAT_COLUMNS])
    t = sim.cfg.t0
    while t < sim.tl.end:
        st = round(abs(sim.rng.gauss(1.0, 0.8)))
        us = 10 + sim.rng.randrange(5)
        sy = 3 + sim.rng.randrange(3)
        row = [1, 0, 0, 5_000_000, 100_000, 1_500_000, 0, 0, 0, 20, 900, 1500, us, sy]
        row += [100 - us - sy - st, 0, st]
        w.writerow([f"{t:.3f}", *row])
        t += 1.0
    path.write_text(buf.getvalue())


def generate(cfg: SynthConfig, root: Path) -> Path:
    """Write one synthetic run under `root` and return its directory."""
    sim = _Sim(cfg)
    reqs = sim.run()
    run_id = (
        "r_"
        + random.Random(f"runid:{cfg.seed}:{cfg.fault_id}").getrandbits(64).to_bytes(8, "big").hex()
    )
    run_dir = Path(root) / run_id
    run_dir.mkdir(parents=True)
    _write_traces(sim, reqs, run_dir / "traces.jsonl.gz")
    _write_metrics(sim, run_dir / "metrics.json.gz")
    _write_docker(sim, run_dir / "docker_stats.csv")
    _write_vmstat(sim, run_dir / "host_vmstat.csv")
    write_records(
        [
            RequestRecord(
                request_id=r.rid[:16],
                planned_ts=round(r.t, 6),
                sent_ts=round(r.t, 6),
                latency_ms=round((r.end - r.t) * 1000, 3),
                status=str(r.status),
                client_id=r.client,
                prompt_id=r.prompt_id,
                prompt_label="malicious" if r.malicious else "benign",
            )
            for r in reqs
        ],
        run_dir / "requests.csv.gz",
    )
    (run_dir / "incident.json").write_text(
        json.dumps({"incident_time": utc_iso(sim.tl.issue)}) + "\n"  # D-120
    )
    f3_rps = round(sim.bucket_rate, 3)
    fault = catalog(f3_rps=f3_rps, duration_s=int(cfg.fault_s))[cfg.fault_id]
    tl = sim.tl
    GroundTruth(
        run_id=run_id,
        fault_id=fault.fault_id,
        fault_name=fault.fault_name,
        difficulty=fault.difficulty,
        component=fault.component,
        fault_type=fault.fault_type,
        params=dict(fault.params),
        inject_issued_at=utc_iso(tl.issue),
        inject_confirmed_at=utc_iso(tl.confirm),
        revert_issued_at=utc_iso(tl.revert_issue),
        revert_confirmed_at=utc_iso(tl.revert_confirm),
        injection_verified=True,
        injector_git_sha="synthetic",
    ).write(run_dir)
    (run_dir / "injector.log").write_text(
        f"{utc_iso(tl.issue)} inject {fault.fault_id} {fault.fault_name}\n"
        f"{utc_iso(tl.revert_issue)} revert {fault.fault_id} {fault.fault_name}\n"
    )
    traces = len({r.rid for r in reqs})  # every request has a gateway server span here
    ratio = traces / len(reqs) if reqs else 0.0
    manifest = {
        "run_id": run_id,
        "git_sha": "synthetic",
        "image_digests": {},
        "config_hashes": {},
        "seeds": {"synthetic": cfg.seed},
        "load_rps": cfg.rate_rps,
        "scrape_interval_s": cfg.scrape_s,
        "loadgen_timeout_s": CLIENT_TIMEOUT_S,
        "phases": {
            "run_start": cfg.t0,
            "settle_end": cfg.t0 + cfg.settle_s,
            "export_end": tl.end,
        },
        "trace_completeness": {
            "traces": traces,
            "loadgen_requests": len(reqs),
            "ratio": ratio,
            "threshold": TRACE_COMPLETENESS_MIN,
            "below_threshold": ratio < TRACE_COMPLETENESS_MIN,
        },
        "flags": [] if ratio >= TRACE_COMPLETENESS_MIN else ["trace_completeness_below_0.99"],
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return run_dir
