"""Recording loader and RCA views (PLAN.md "Recording layout" and "RCA views").

`load_view` reads only the files that belong to the requested view. It never opens
`ground_truth.json` or `injector.log`. From `manifest.json` it reads exactly two
fields (`phases.settle_end`, `loadgen_timeout_s`). Ground truth is read with
`load_ground_truth`, which only the scorer uses.

File formats: RECORDING_FORMAT.md (D-147).
"""

from __future__ import annotations

import csv
import gzip
import io
import json
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from blastradius.rca.topology import JOBS, V01, Topology

FULL = "full"
APP_ONLY = "app_only"
VIEWS = (FULL, APP_ONLY)
DEFAULT_CUT_S = 120.0

INCIDENT_FILE = "incident.json"
TRACES_FILE = "traces.jsonl.gz"
METRICS_GLOB = "metrics.*"
VMSTAT_FILE = "host_vmstat.csv"
DOCKER_FILE = "docker_stats.csv"
REQUESTS_FILE = "requests.csv.gz"
GROUND_TRUTH_FILE = "ground_truth.json"
INJECTOR_LOG = "injector.log"
MANIFEST_FILE = "manifest.json"
NEVER_IN_VIEW = (GROUND_TRUTH_FILE, INJECTOR_LOG)
DEFAULT_LOADGEN_TIMEOUT_S = 15.0  # loadgen CLIENT_TIMEOUT_S, used if the manifest has none
RUNNING = "running"

# Loadgen columns removed from both views (STAGE1.md, D-072).
DROPPED_REQUEST_COLUMNS = ("prompt_id", "prompt_label")
APP_JOBS = frozenset(JOBS.values())

_KINDS = {0: "unspecified", 1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}
_STATUS = {0: "unset", 1: "ok", 2: "error"}


@dataclass(frozen=True)
class Span:
    trace_id: str
    span_id: str
    parent_span_id: str
    service: str
    name: str
    kind: str  # server, client, internal, ...
    start: float  # unix seconds
    end: float
    status: str  # unset, ok, error
    status_message: str
    attributes: dict = field(hash=False)
    events: tuple = field(default=(), hash=False)  # (name, attributes) pairs

    @property
    def duration(self) -> float:
        return self.end - self.start

    def exception_types(self) -> list[str]:
        return [
            str(attrs.get("exception.type", ""))
            for name, attrs in self.events
            if name == "exception"
        ]


@dataclass(frozen=True)
class Series:
    name: str
    labels: dict = field(hash=False)  # without __name__
    samples: tuple[tuple[float, float], ...] = field(hash=False)


@dataclass(frozen=True)
class RequestRow:
    request_id: str
    planned_ts: float
    sent_ts: float | None
    latency_ms: float | None
    status: str
    client_id: str
    visible_ts: float  # when the result was known to the load generator


def visible_at(
    planned_ts: float,
    sent_ts: float | None,
    latency_ms: float | None,
    status: str,
    timeout_s: float = DEFAULT_LOADGEN_TIMEOUT_S,
) -> float:
    """RECORDING_FORMAT.md "Cuts": overflow at planned time, timeout at send time +
    the loadgen timeout, everything else at send time + latency."""
    if sent_ts is None or status == "overflow":
        return planned_ts
    if status == "timeout":
        return sent_ts + timeout_s
    return sent_ts + (latency_ms or 0.0) / 1000.0


@dataclass(frozen=True)
class DockerRow:
    ts: float
    container: str
    state: str  # Docker state; usage is None unless running
    cpu_pct: float | None
    mem_bytes: float | None
    mem_limit_bytes: float | None
    mem_anon_bytes: float | None = None  # v0.2 recordings only (D-175)


@dataclass(frozen=True)
class VmstatRow:
    ts: float
    steal: float
    values: dict = field(hash=False)


@dataclass(frozen=True)
class View:
    """One RCA view of one recording, cut at `end`. Methods get this plus the
    incident time and nothing else."""

    kind: str
    end: float
    spans: tuple[Span, ...]
    series: tuple[Series, ...]
    requests: tuple[RequestRow, ...]
    docker: tuple[DockerRow, ...] | None  # None in the app-only view
    vmstat: tuple[VmstatRow, ...] | None  # None in the app-only view
    settle_end: float | None = None  # from the manifest; baselines start after it
    # System description the methods get (D-131, D-179); v0.1 unless chosen.
    topology: Topology = V01

    @property
    def analysis_start(self) -> float:
        """Earliest time a baseline may use: data start, clipped at the settle end."""
        if self.settle_end is None:
            return self.start
        return max(self.start, self.settle_end)

    @property
    def start(self) -> float:
        times = [s.start for s in self.spans[:1]]
        times += [s.samples[0][0] for s in self.series if s.samples]
        times += [r.planned_ts for r in self.requests[:1]]
        return min(times) if times else self.end

    def cut(self, end: float) -> View:
        """The same view with only what was observable by `end`."""
        if end > self.end:
            raise ValueError("cannot extend a view")
        return replace(
            self,
            end=end,
            spans=tuple(s for s in self.spans if s.end <= end),
            series=tuple(
                Series(s.name, s.labels, tuple(p for p in s.samples if p[0] <= end))
                for s in self.series
            ),
            requests=tuple(r for r in self.requests if r.visible_ts <= end),
            docker=None if self.docker is None else tuple(d for d in self.docker if d.ts <= end),
            vmstat=None if self.vmstat is None else tuple(v for v in self.vmstat if v.ts <= end),
        )


# Parsing helpers


def parse_utc(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    return (gzip.decompress(raw) if path.suffix == ".gz" else raw).decode()


def _otlp_value(v: dict) -> Any:
    if "stringValue" in v:
        return v["stringValue"]
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "arrayValue" in v:
        return [_otlp_value(x) for x in v["arrayValue"].get("values", [])]
    return None


def _otlp_attrs(items: list | None) -> dict:
    return {a["key"]: _otlp_value(a.get("value", {})) for a in items or []}


def _enum(value: Any, table: dict[int, str], prefix: str) -> str:
    """OTLP JSON enums come as ints or as names like SPAN_KIND_SERVER (D-129)."""
    if value is None or value == "":
        return table[0]
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        return table.get(int(value), table[0])
    name = str(value)
    if name.startswith(prefix):
        name = name[len(prefix) :]
    return name.lower()


def spans_from_otlp(payload: dict) -> list[Span]:
    """Spans from one api_v3 response ({"result": {"resourceSpans": ...}}) or a
    bare {"resourceSpans": ...} object."""
    body = payload.get("result", payload)
    out: list[Span] = []
    for rs in body.get("resourceSpans", []):
        service = str(_otlp_attrs(rs.get("resource", {}).get("attributes")).get("service.name", ""))
        for ss in rs.get("scopeSpans", []):
            for sp in ss.get("spans", []):
                status = sp.get("status", {}) or {}
                out.append(
                    Span(
                        trace_id=sp["traceId"],
                        span_id=sp["spanId"],
                        parent_span_id=sp.get("parentSpanId", "") or "",
                        service=service,
                        name=sp.get("name", ""),
                        kind=_enum(sp.get("kind"), _KINDS, "SPAN_KIND_"),
                        start=int(sp["startTimeUnixNano"]) / 1e9,
                        end=int(sp["endTimeUnixNano"]) / 1e9,
                        status=_enum(status.get("code"), _STATUS, "STATUS_CODE_"),
                        status_message=str(status.get("message", "")),
                        attributes=_otlp_attrs(sp.get("attributes")),
                        events=tuple(
                            (e.get("name", ""), _otlp_attrs(e.get("attributes")))
                            for e in sp.get("events", []) or []
                        ),
                    )
                )
    return out


def load_spans(path: Path) -> list[Span]:
    """One JSON object per line; spans seen in several lines (a trace returned for
    each service queried) are kept once (D-129)."""
    seen: set[tuple[str, str]] = set()
    out: list[Span] = []
    for line in _read_text(path).splitlines():
        if not line.strip():
            continue
        for span in spans_from_otlp(json.loads(line)):
            key = (span.trace_id, span.span_id)
            if key not in seen:
                seen.add(key)
                out.append(span)
    out.sort(key=lambda s: (s.end, s.start))
    return out


def series_from_prometheus(payload: Any) -> list[Series]:
    """Series from a Prometheus query_range response, or a list of them (D-130)."""
    responses = payload if isinstance(payload, list) else [payload]
    merged: dict[tuple, dict[float, float]] = {}
    for resp in responses:
        data = resp.get("data", resp)
        if data.get("resultType", "matrix") != "matrix":
            raise ValueError("expected a matrix result")
        for item in data.get("result", []):
            labels = dict(item.get("metric", {}))
            name = labels.pop("__name__", "")
            key = (name, tuple(sorted(labels.items())))
            points = merged.setdefault(key, {})
            for ts, value in item.get("values", []):
                points[float(ts)] = float(value)
    return [
        Series(name, dict(lbl), tuple(sorted(points.items())))
        for (name, lbl), points in sorted(merged.items())
    ]


def load_series(run_dir: Path) -> list[Series]:
    paths = sorted(run_dir.glob(METRICS_GLOB))
    if not paths:
        return []
    if len(paths) > 1:
        raise ValueError(f"more than one metrics file in {run_dir}: {paths}")
    path = paths[0]
    if not path.name.endswith((".json", ".json.gz")):
        raise ValueError(f"unsupported metrics format: {path.name}")
    return series_from_prometheus(json.loads(_read_text(path)))


def _opt_float(v: str | None) -> float | None:
    return None if v is None or v == "" else float(v)


def load_requests(path: Path, timeout_s: float = DEFAULT_LOADGEN_TIMEOUT_S) -> list[RequestRow]:
    rows = []
    for row in csv.DictReader(io.StringIO(_read_text(path))):
        for col in DROPPED_REQUEST_COLUMNS:
            row.pop(col, None)
        planned = float(row["planned_ts"])
        sent = _opt_float(row.get("sent_ts"))
        latency = _opt_float(row.get("latency_ms"))
        rows.append(
            RequestRow(
                request_id=row["request_id"],
                planned_ts=planned,
                sent_ts=sent,
                latency_ms=latency,
                status=row["status"],
                client_id=row.get("client_id", ""),
                visible_ts=visible_at(planned, sent, latency, row["status"], timeout_s),
            )
        )
    rows.sort(key=lambda r: r.visible_ts)
    return rows


def load_docker(path: Path) -> list[DockerRow]:
    rows = [
        DockerRow(
            ts=float(r["ts"]),
            container=r["container"],
            state=r.get("state") or RUNNING,
            cpu_pct=_opt_float(r.get("cpu_pct")),
            mem_bytes=_opt_float(r.get("mem_bytes")),
            mem_limit_bytes=_opt_float(r.get("mem_limit_bytes")),
            mem_anon_bytes=_opt_float(r.get("mem_anon_bytes")),
        )
        for r in csv.DictReader(io.StringIO(_read_text(path)))
    ]
    rows.sort(key=lambda r: r.ts)
    return rows


def load_vmstat(path: Path) -> list[VmstatRow]:
    rows = []
    for r in csv.DictReader(io.StringIO(_read_text(path))):
        values = {k: float(v) for k, v in r.items() if k != "ts" and v not in ("", None)}
        rows.append(VmstatRow(ts=float(r["ts"]), steal=values.get("st", 0.0), values=values))
    rows.sort(key=lambda r: r.ts)
    return rows


# Views


# D-163: the only manifest fields the loader reads. Methods get the settle marker
# (View.settle_end); the loadgen timeout only decides when a timed-out request
# becomes visible in a cut. Every other manifest field (run timing, reset, loadgen,
# export, checks, label, flags, images, seeds) is for the scorer and audits only.
METHOD_MANIFEST_FIELDS = ("phases.settle_end", "loadgen_timeout_s")


@dataclass(frozen=True)
class RunMeta:
    """The only manifest fields a view uses (METHOD_MANIFEST_FIELDS)."""

    settle_end: float | None
    loadgen_timeout_s: float


def load_run_meta(run_dir: Path) -> RunMeta:
    path = Path(run_dir) / MANIFEST_FILE
    raw = json.loads(path.read_text()) if path.is_file() else {}
    settle = (raw.get("phases") or {}).get("settle_end")
    timeout = raw.get("loadgen_timeout_s")
    return RunMeta(
        settle_end=None if settle is None else float(settle),
        loadgen_timeout_s=DEFAULT_LOADGEN_TIMEOUT_S if timeout is None else float(timeout),
    )


def load_incident_time(run_dir: Path) -> float:
    return parse_utc(json.loads((Path(run_dir) / INCIDENT_FILE).read_text())["incident_time"])


def is_app_series(s: Series, topology: Topology = V01) -> bool:
    """App-only view: series scraped from the three services, without `up` and
    scrape metadata (PLAN.md, D-132)."""
    if s.name == "up" or s.name.startswith("scrape_"):
        return False
    return s.labels.get("job") in frozenset(topology.jobs.values())


def load_view(
    run_dir: Path,
    kind: str,
    cut_s: float | None = DEFAULT_CUT_S,
    topology: Topology = V01,
) -> View:
    """Build an RCA view. With `cut_s`, keep only what was observable by incident
    time + cut_s (D-133). `cut_s=None` keeps the whole recording."""
    if kind not in VIEWS:
        raise ValueError(f"view must be one of {VIEWS}")
    run_dir = Path(run_dir)
    meta = load_run_meta(run_dir)
    spans = load_spans(run_dir / TRACES_FILE)
    series = load_series(run_dir)
    requests = load_requests(run_dir / REQUESTS_FILE, meta.loadgen_timeout_s)
    docker = vmstat = None
    if kind == FULL:
        docker = load_docker(run_dir / DOCKER_FILE)
        vmstat = load_vmstat(run_dir / VMSTAT_FILE)
    else:
        series = [s for s in series if is_app_series(s, topology)]
    end_candidates = [s.end for s in spans[-1:]] + [r.visible_ts for r in requests[-1:]]
    end_candidates += [s.samples[-1][0] for s in series if s.samples]
    view = View(
        kind=kind,
        end=max(end_candidates, default=0.0),
        spans=tuple(spans),
        series=tuple(series),
        requests=tuple(requests),
        docker=None if docker is None else tuple(docker),
        vmstat=None if vmstat is None else tuple(vmstat),
        settle_end=meta.settle_end,
        topology=topology,
    )
    if cut_s is not None:
        view = view.cut(min(view.end, load_incident_time(run_dir) + cut_s))
    return view


def load_ground_truth(run_dir: Path) -> dict:
    """For scoring only. Never passed to a method."""
    return json.loads((Path(run_dir) / GROUND_TRUTH_FILE).read_text())
