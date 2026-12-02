"""Recorder: the files of one run directory, as RECORDING_FORMAT.md on branch
rca-methods specifies (D-147 there; D-112 here).

  traces.jsonl.gz    one trace per line, each the api_v3 response for that trace
  metrics.json.gz    list of Prometheus instant-query responses with a range
                     selector: raw samples, consecutive windows, no overlap
  host_vmstat.csv    ts plus the vmstat columns, 1 s, first line dropped
  docker_stats.csv   ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes; every
                     container of the project, stopped ones with empty values
  requests.csv.gz    loadgen log, unchanged
  incident.json      {"incident_time": <ISO UTC>}
  ground_truth.json  injector output (never in an RCA view)
  injector.log       (never in an RCA view)
  manifest.json      run metadata; no fault ID, name, component or type

service.instance.id stays in the raw traces (D-100): the loader keeps it in the
full view and replaces it in the app-only view.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from blastradius.jaeger import trace_ids

TRACE_SERVICES = ("gateway", "checker", "mock_llm")
TRACE_LIST_WINDOW_S = 10.0
TRACE_LIST_LIMIT = 1000
TRACE_MIN_WINDOW_S = 0.25
METRICS_WINDOW_S = 300.0
COMPLETENESS_THRESHOLD = 0.99
COMPLETENESS_FLAG = "trace_completeness_below_0.99"
# mem_anon_bytes: cgroup v2 memory.stat anon (v0.2, D-175); empty in v0.1 recordings.
DOCKER_COLUMNS = [
    "ts", "container", "state", "cpu_pct", "mem_bytes", "mem_limit_bytes", "mem_anon_bytes",
]  # fmt: skip
CONFIG_FILES = (
    "deploy/compose.yaml",
    "deploy/prometheus.yml",
    "deploy/jaeger.yaml",
    "deploy/toxiproxy.json",
    "deploy/checker/policy.yaml",
    "deploy/checker/policy_block_all.yaml",
    "deploy/Dockerfile",
    "uv.lock",
)


# --- traces ---------------------------------------------------------------


class TraceListError(RuntimeError):
    pass


def list_trace_ids(
    find_raw: Callable[[str, float, float, int], dict],
    service: str,
    start: float,
    end: float,
    window_s: float = TRACE_LIST_WINDOW_S,
    limit: int = TRACE_LIST_LIMIT,
    min_window_s: float = TRACE_MIN_WINDOW_S,
) -> set[str]:
    """Trace IDs for one service over [start, end). A window that returns `limit`
    traces may be truncated, so it is split in half until no window hits it."""
    out: set[str] = set()
    pending = []
    t = start
    while t < end:
        pending.append((t, min(end, t + window_s)))
        t += window_s
    while pending:
        a, b = pending.pop()
        ids = trace_ids(find_raw(service, a, b, limit))
        if len(ids) >= limit:
            if b - a <= min_window_s:
                raise TraceListError(f"{service}: {len(ids)} traces in {b - a:.3f} s window")
            mid = (a + b) / 2
            pending += [(a, mid), (mid, b)]
            continue
        out |= ids
    return out


def export_traces(
    find_raw: Callable[[str, float, float, int], dict],
    get_raw: Callable[[str], dict],
    start: float,
    end: float,
    path: Path,
    workers: int = 8,
) -> int:
    """List IDs per service, take the union, fetch each trace once, write one per
    line in sorted ID order. Returns the number of traces written."""
    ids: set[str] = set()
    for service in TRACE_SERVICES:
        ids |= list_trace_ids(find_raw, service, start, end)
    ordered = sorted(ids)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        payloads = list(pool.map(get_raw, ordered))
    with gzip.open(path, "wt") as f:
        for payload in payloads:
            f.write(json.dumps(payload, separators=(",", ":")) + "\n")
    return len(ordered)


def _is_server(kind) -> bool:
    return kind in (2, "2", "SPAN_KIND_SERVER")


def gateway_server_trace_ids(path: Path) -> set[str]:
    """Trace IDs in traces.jsonl.gz that contain a gateway server span."""
    out = set()
    with gzip.open(path, "rt") as f:
        for line in f:
            payload = json.loads(line)
            rss = payload.get("result", payload).get("resourceSpans", [])
            for rs in rss:
                attrs = {a["key"]: a.get("value", {}) for a in rs["resource"].get("attributes", [])}
                if attrs.get("service.name", {}).get("stringValue") != "gateway":
                    continue
                for ss in rs.get("scopeSpans", []):
                    for sp in ss.get("spans", []):
                        if _is_server(sp.get("kind")):
                            out.add(sp["traceId"])
    return out


def trace_completeness(traces: int, loadgen_requests: int) -> dict:
    ratio = traces / loadgen_requests if loadgen_requests else 0.0
    return {
        "traces": traces,
        "loadgen_requests": loadgen_requests,
        "ratio": round(ratio, 5),
        "threshold": COMPLETENESS_THRESHOLD,
        "below_threshold": ratio < COMPLETENESS_THRESHOLD,
    }


# --- metrics --------------------------------------------------------------


def metric_windows(start: float, end: float, window_s: float = METRICS_WINDOW_S):
    """(eval time, range in ms) pairs covering (start, end] with no overlap."""
    out = []
    t = start
    while t < end:
        nxt = min(end, t + window_s)
        out.append((nxt, round((nxt - t) * 1000)))
        t = nxt
    return out


def export_metrics(
    query: Callable[[str, float], dict], start: float, end: float, path: Path
) -> dict:
    """Raw samples: one instant query with a range selector per window."""
    responses = []
    for t, range_ms in metric_windows(start, end):
        resp = query(f'{{__name__=~".+"}}[{range_ms}ms]', t)
        if resp.get("status") != "success" or resp["data"]["resultType"] != "matrix":
            raise RuntimeError(f"prometheus query failed at {t}: {str(resp)[:300]}")
        responses.append(resp)
    path.write_bytes(gzip.compress(json.dumps(responses).encode(), mtime=0))
    series = {
        json.dumps(item["metric"], sort_keys=True)
        for r in responses
        for item in r["data"]["result"]
    }
    samples = sum(len(item["values"]) for r in responses for item in r["data"]["result"])
    return {"windows": len(responses), "series": len(series), "samples": samples}


def up_samples(path: Path) -> dict[str, list[tuple[float, float]]]:
    """`up` samples per job from metrics.json.gz."""
    out: dict[str, list[tuple[float, float]]] = {}
    for resp in json.loads(gzip.decompress(path.read_bytes())):
        for item in resp["data"]["result"]:
            m = item["metric"]
            if m.get("__name__") == "up":
                out.setdefault(m.get("job", "?"), []).extend(
                    (float(ts), float(v)) for ts, v in item["values"]
                )
    return {k: sorted(v) for k, v in out.items()}


# --- host files -----------------------------------------------------------


def vmstat_csv(lines: Iterable[str]) -> str:
    """'<ts> <vmstat line>' lines (hostmon.Recorder) to CSV with a ts column and
    every vmstat column. The first data line (averages since boot) is dropped."""
    cols: list[str] | None = None
    rows: list[list[str]] = []
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        ts, fields = parts[0], parts[1:]
        if "st" in fields and "us" in fields:
            cols = fields
            continue
        if cols is None or len(fields) != len(cols) or not all(p.isdigit() for p in fields):
            continue
        rows.append([ts, *fields])
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["ts", *(cols or [])])
    for row in rows[1:]:
        w.writerow(row)
    return buf.getvalue()


@dataclass
class DockerSample:
    ts: float
    container: str
    state: str
    cpu_pct: float | None
    mem_bytes: int | None
    mem_limit_bytes: int | None
    mem_anon_bytes: int | None = None


def merge_docker_sample(
    ts: float,
    ps_lines: list[str],
    stats: dict[str, tuple[float, int, int]],
    anon: dict[str, int] | None = None,
) -> list[DockerSample]:
    """`docker ps -a` lines ('name<TAB>state') plus parsed `docker stats` values
    for running containers -> one row per container."""
    out = []
    for line in ps_lines:
        if not line.strip():
            continue
        name, state = line.split("\t", 1)
        running = state.strip() == "running"
        values = stats.get(name) if running else None
        anon_bytes = (anon or {}).get(name) if running else None
        out.append(
            DockerSample(ts, name, state.strip(), *(values or (None, None, None)), anon_bytes)
        )
    return sorted(out, key=lambda s: s.container)


def docker_csv_header() -> str:
    return ",".join(DOCKER_COLUMNS) + "\n"


def docker_csv_rows(samples: Iterable[DockerSample]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for s in samples:
        w.writerow(
            [
                f"{s.ts:.3f}",
                s.container,
                s.state,
                "" if s.cpu_pct is None else f"{s.cpu_pct:.2f}",
                "" if s.mem_bytes is None else s.mem_bytes,
                "" if s.mem_limit_bytes is None else s.mem_limit_bytes,
                "" if s.mem_anon_bytes is None else s.mem_anon_bytes,
            ]
        )
    return buf.getvalue()


# --- manifest -------------------------------------------------------------


def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def config_hashes(repo: Path, files: tuple[str, ...] = CONFIG_FILES) -> dict[str, str | None]:
    return {name: file_sha256(repo / name) for name in files}


FORBIDDEN_MANIFEST_KEYS = ("fault_id", "fault_name", "component", "fault_type", "difficulty")


def check_manifest_has_no_fault(manifest: dict, ground_truth: dict) -> None:
    """Raise if the manifest names the fault in a key or carries a ground-truth
    fault value (a fault ID, name or type) anywhere in its text."""
    text = json.dumps(manifest)
    for key in FORBIDDEN_MANIFEST_KEYS:
        if f'"{key}"' in text:
            raise ValueError(f"manifest contains key {key}")
    for key in ("fault_id", "fault_name", "fault_type"):
        value = ground_truth.get(key)
        if value and value != "none" and f'"{value}"' in text:
            raise ValueError(f"manifest contains ground truth value {value}")
