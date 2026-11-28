"""Baseline noise check (STAGE1.md step 12, D-078, collector details in D-102).

Runs on the server host:
  uv run python -m blastradius.scripts.baseline --rate R --seed S --label session-1

Steps: check all containers are up; start vmstat 1 s and docker stats about every
2 s; run the load generator for warm-up + duration seconds; wait for span export;
export the traces of the scored window from Jaeger; write
out/baseline/<UTC timestamp>-<label>/ with report.md, summary.json and the raw
files (requests.csv.gz, traces.jsonl.gz, vmstat.txt, docker_stats.csv,
memory_peak.json, container_states.json).

The scored window starts `warmup` seconds after the first planned request and
lasts `duration` seconds. Requests are assigned by planned send time, spans by
start time.
"""

from __future__ import annotations

import argparse
import gzip
import json
import shutil
import statistics
import subprocess
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from blastradius.jaeger import Span
from blastradius.loadgen.runner import RequestRecord, percentile, read_records
from blastradius.scripts import hostmon, noise

WARMUP_S = 60.0
DURATION_S = 600.0
EXPORT_WAIT_S = 10.0
EXPORT_CHUNK_S = 10.0
REDIS_FAILURE_LIMIT = 0.001  # D-089 follow-up rule: above 0.1% raise the timeout
TRACE_COMPLETENESS_MIN = 0.99
LAG_P99_LIMIT_MS = 50.0
TOTAL_MEMORY_LIMIT_MIB = 3 * 1024
COMPOSE = ["docker", "compose", "-f", "deploy/compose.yaml"]
EXPECTED_SERVICES = {
    "gateway",
    "checker",
    "mock_llm",
    "redis",
    "toxiproxy",
    "jaeger",
    "prometheus",
    "loadgen",
}

# (label, predicate) for the per-service latency samples, all from spans.
SPAN_SERIES = {
    "gateway": lambda s: s.service == "gateway" and s.kind == "2" and s.name == "POST /v1/chat",
    "checker": lambda s: s.service == "checker" and s.kind == "2" and s.name == "POST /classify",
    "mock_llm": lambda s: (
        s.service == "mock_llm" and s.kind == "2" and s.name == "POST /v1/messages"
    ),
    "redis_client": lambda s: (
        s.service == "gateway" and s.kind == "3" and s.attributes.get("db.system") == "redis"
    ),
}
ERROR_STATUS = {"2", "STATUS_CODE_ERROR"}


def series_samples(spans: list[Span], start: float, end: float) -> dict[str, list]:
    out: dict[str, list[tuple[float, float]]] = {k: [] for k in SPAN_SERIES}
    for s in spans:
        ts = s.start_ns / 1e9
        if not start <= ts < end:
            continue
        for key, pred in SPAN_SERIES.items():
            if pred(s):
                out[key].append((ts, (s.end_ns - s.start_ns) / 1e6))
    return out


def _pcts(values: list[float]) -> dict:
    return {
        "n": len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
    }


def analyse(
    records: list[RequestRecord],
    spans: list[Span],
    vmstat: list[hostmon.VmstatRow],
    stats: list[hostmon.StatsRow],
    cgroup_peaks: dict | None,
    window: tuple[float, float],
    problems: list[str],
) -> dict:
    start, end = window
    scored = [r for r in records if start <= r.planned_ts < end]
    answered = [r for r in scored if r.status.isdigit()]
    statuses: dict[str, int] = {}
    for r in scored:
        statuses[r.status] = statuses.get(r.status, 0) + 1
    lags = [(r.sent_ts - r.planned_ts) * 1000.0 for r in scored if r.sent_ts is not None]

    samples = series_samples(spans, start, end)
    services = {}
    for key, values in samples.items():
        windows = noise.window_percentiles(values, start, end)
        services[key] = {
            "whole": _pcts([d for _, d in values]),
            "windows": windows,
            "variation": noise.variation(windows),
        }

    redis_spans = [s for s in spans if SPAN_SERIES["redis_client"](s)]
    redis_errors = sum(
        1 for s in redis_spans if start <= s.start_ns / 1e9 < end and s.status_code in ERROR_STATUS
    )
    n_503 = statuses.get("503", 0)
    redis_failure_rate = n_503 / len(scored) if scored else None

    traced_ids = {
        str(s.attributes["gateway.request_id"])
        for s in spans
        if SPAN_SERIES["gateway"](s) and "gateway.request_id" in s.attributes
    }
    completeness_all = noise.trace_completeness({r.request_id for r in scored}, traced_ids)
    completeness_answered = noise.trace_completeness({r.request_id for r in answered}, traced_ids)

    vm_window = [r for r in vmstat if start <= r.ts < end]
    steal_minutes = []
    for i in range(int((end - start) // 60)):
        rows = [r.st for r in vm_window if start + 60 * i <= r.ts < start + 60 * (i + 1)]
        steal_minutes.append(statistics.fmean(rows) if rows else None)
    steal = hostmon.steal_summary(vmstat, start, end) | {"per_minute_mean": steal_minutes}

    memory = hostmon.memory_summary(stats, start, end)
    n5xx = sum(1 for r in answered if int(r.status) >= 500)

    checks = {
        "redis_failure_rate": {
            "value": redis_failure_rate,
            "limit": REDIS_FAILURE_LIMIT,
            "pass": redis_failure_rate is not None and redis_failure_rate <= REDIS_FAILURE_LIMIT,
        },
        "trace_completeness": {
            "value": completeness_all,
            "limit": TRACE_COMPLETENESS_MIN,
            "pass": completeness_all >= TRACE_COMPLETENESS_MIN,
        },
        "loadgen_lag_p99_ms": {
            "value": percentile(lags, 99),
            "limit": LAG_P99_LIMIT_MS,
            "pass": bool(lags) and percentile(lags, 99) < LAG_P99_LIMIT_MS,
        },
        "total_memory_peak_mib": {
            "value": memory["total_peak_mib"],
            "limit": TOTAL_MEMORY_LIMIT_MIB,
            "pass": memory["total_peak_mib"] is not None
            and memory["total_peak_mib"] < TOTAL_MEMORY_LIMIT_MIB,
        },
        "containers_stable": {"value": problems, "limit": [], "pass": not problems},
    }
    return {
        "window": {"start": start, "end": end, "seconds": end - start},
        "requests": {
            "scored": len(scored),
            "answered": len(answered),
            "status_counts": dict(sorted(statuses.items())),
            "5xx": n5xx,
            "lag_ms_p50": percentile(lags, 50),
            "lag_ms_p99": percentile(lags, 99),
            "lag_ms_max": max(lags) if lags else None,
            "client_latency_ms": _pcts(
                [r.latency_ms for r in answered if r.latency_ms is not None]
            ),
        },
        "services": services,
        "redis": {
            "gateway_503": n_503,
            "failure_rate": redis_failure_rate,
            "client_spans": len(redis_spans),
            "client_spans_error": redis_errors,
        },
        "trace_completeness": {"all": completeness_all, "answered": completeness_answered},
        "steal": steal,
        "memory_docker_stats": memory,
        "memory_cgroup_peak": cgroup_peaks,
        "checks": checks,
        "passed": all(c["pass"] for c in checks.values()),
    }


def _f(v, digits: int = 2) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def render_report(meta: dict, s: dict) -> str:
    lines = [
        f"# Baseline noise check: {meta['label']}",
        "",
        f"- Started (UTC): {meta['started_utc']}",
        f"- Load: {meta['rate']} rps, seed {meta['seed']}, warm-up {meta['warmup_s']:.0f} s "
        f"(not scored), scored {s['window']['seconds']:.0f} s",
        f"- Git SHA: {meta['git_sha']}; checker cpu_iterations: {meta['checker_cpu_iterations']}",
        f"- Overall: {'PASS' if s['passed'] else 'FAIL'}",
        "",
        "## Checks",
        "",
        "| Check | Value | Limit | Pass |",
        "|-------|-------|-------|------|",
    ]
    for name, c in s["checks"].items():
        value = c["value"]
        shown = (
            ("none" if not value else "; ".join(value)) if isinstance(value, list) else _f(value, 5)
        )
        limit = "none" if isinstance(c["limit"], list) else _f(c["limit"], 5)
        lines.append(f"| {name} | {shown} | {limit} | {'yes' if c['pass'] else 'no'} |")
    r = s["requests"]
    lines += [
        "",
        "## Requests (loadgen)",
        "",
        f"- Scored requests: {r['scored']}, answered: {r['answered']}, 5xx: {r['5xx']}",
        f"- Status counts: {json.dumps(r['status_counts'])}",
        f"- Schedule lag ms: p50 {_f(r['lag_ms_p50'])}, p99 {_f(r['lag_ms_p99'])}, "
        f"max {_f(r['lag_ms_max'])}",
        f"- Client latency ms (through Toxiproxy): p50 {_f(r['client_latency_ms']['p50'])}, "
        f"p95 {_f(r['client_latency_ms']['p95'])}, p99 {_f(r['client_latency_ms']['p99'])}",
        "",
        "## Latency per service (span durations, ms)",
        "",
        "Whole period, and variance and coefficient of variation (CV) of the "
        "per-minute percentiles across the windows.",
        "",
        "| Series | n | p50 | p95 | p99 | CV p50 | CV p95 | CV p99 | Var p50 | Var p95 | Var p99 |",
        "|--------|---|-----|-----|-----|--------|--------|--------|---------|---------|---------|",
    ]
    for key, svc in s["services"].items():
        w, v = svc["whole"], svc["variation"]
        lines.append(
            f"| {key} | {w['n']} | {_f(w['p50'])} | {_f(w['p95'])} | {_f(w['p99'])} | "
            f"{_f(v['p50']['cv'], 3)} | {_f(v['p95']['cv'], 3)} | {_f(v['p99']['cv'], 3)} | "
            f"{_f(v['p50']['variance'], 3)} | {_f(v['p95']['variance'], 3)} | "
            f"{_f(v['p99']['variance'], 3)} |"
        )
    lines += ["", "### Per 1-minute window", ""]
    for key, svc in s["services"].items():
        lines += [
            f"**{key}**",
            "",
            "| Window | n | p50 | p95 | p99 |",
            "|--------|---|-----|-----|-----|",
        ]
        for w in svc["windows"]:
            lines.append(
                f"| {w['window']} | {w['count']} | {_f(w['p50'])} | {_f(w['p95'])} | "
                f"{_f(w['p99'])} |"
            )
        lines.append("")
    st, rd = s["steal"], s["redis"]
    lines += [
        "## CPU steal (vmstat 1 s, percent)",
        "",
        f"- Samples: {st['samples']}, mean {_f(st['steal_mean'], 3)}, max {_f(st['steal_max'], 0)}",
        f"- Host idle mean {_f(st['idle_mean'], 1)}, user + system mean "
        f"{_f(st.get('user_sys_mean'), 1)}",
        "- Per-minute mean: " + ", ".join(_f(x, 3) for x in st["per_minute_mean"]),
        "",
        "## Redis",
        "",
        f"- Gateway 503 (Redis failure or timeout): {rd['gateway_503']} "
        f"(rate {_f(rd['failure_rate'], 5)})",
        f"- Redis client spans: {rd['client_spans']}, with error status: "
        f"{rd['client_spans_error']}",
        "",
        "## Trace completeness",
        "",
        f"- Of all scored loadgen requests: {_f(s['trace_completeness']['all'], 5)}",
        f"- Of answered requests: {_f(s['trace_completeness']['answered'], 5)}",
        "",
        "## Memory per container",
        "",
        "docker stats samples in the scored window (excludes page cache), and cgroup "
        "memory.peak since container start (includes page cache).",
        "",
        "| Service | Mean MiB | Peak MiB | Limit MiB | Peak/limit | cgroup peak MiB | "
        "cgroup peak/limit | CPU % mean | CPU % max |",
        "|---------|----------|----------|-----------|------------|-----------------|"
        "-------------------|------------|-----------|",
    ]
    cg = s.get("memory_cgroup_peak") or {}
    for svc, m in s["memory_docker_stats"]["per_service"].items():
        c = cg.get(svc, {}) if isinstance(cg, dict) else {}
        lines.append(
            f"| {svc} | {_f(m['mean_mib'], 1)} | {_f(m['peak_mib'], 1)} | "
            f"{_f(m['limit_mib'], 0)} | {_f(m['peak_of_limit'], 3)} | "
            f"{_f(c.get('peak_mib'), 1)} | {_f(c.get('peak_of_limit'), 3)} | "
            f"{_f(m['cpu_pct_mean'], 1)} | {_f(m['cpu_pct_max'], 1)} |"
        )
    lines += [
        "",
        f"Total peak (sum per docker stats sample): "
        f"{_f(s['memory_docker_stats']['total_peak_mib'], 1)} MiB",
        "",
    ]
    return "\n".join(lines)


# --- host side ---------------------------------------------------------------------


def _git_sha() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()


def _checker_iterations() -> int | None:
    import httpx

    try:
        return httpx.get("http://127.0.0.1:19002/admin/config", timeout=5).json()["cpu_iterations"]
    except (httpx.HTTPError, KeyError, ValueError):
        return None


def preflight() -> list[hostmon.ContainerState]:
    states = hostmon.container_states()
    seen = {hostmon.service_name(s.name) for s in states if s.status == "running"}
    missing = EXPECTED_SERVICES - seen
    unhealthy = [s.name for s in states if s.health not in ("healthy", "none")]
    if missing or unhealthy:
        raise SystemExit(f"stack not ready: missing {sorted(missing)}, unhealthy {unhealthy}")
    return states


def export_traces(start: float, end: float, rate: float, path: Path) -> list[Span]:
    import httpx

    from blastradius.jaeger import JaegerClient

    seen: dict[tuple[str, str], Span] = {}
    limit = int(rate * EXPORT_CHUNK_S * 3) + 100
    with httpx.Client(timeout=120) as http:
        j = JaegerClient(http)
        t = start
        while t < end:
            for s in j.find_traces("gateway", t, min(end, t + EXPORT_CHUNK_S), limit=limit):
                seen[(s.trace_id, s.span_id)] = s
            t += EXPORT_CHUNK_S
    spans = sorted(seen.values(), key=lambda s: s.start_ns)
    with gzip.open(path, "wt") as f:
        for s in spans:
            f.write(json.dumps(asdict(s)) + "\n")
    return spans


def run(rate: float, seed: int, label: str, warmup_s: float, duration_s: float, root: Path):
    started = datetime.now(UTC)
    out = root / f"{started.strftime('%Y%m%dT%H%M%SZ')}-{label}"
    out.mkdir(parents=True, exist_ok=False)
    before = preflight()
    meta = {
        "label": label,
        "started_utc": started.isoformat(),
        "rate": rate,
        "seed": seed,
        "warmup_s": warmup_s,
        "duration_s": duration_s,
        "git_sha": _git_sha(),
        "checker_cpu_iterations": _checker_iterations(),
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")

    loadgen_name = f"baseline-{out.name}.csv.gz"
    rec = hostmon.Recorder(out).start()
    try:
        proc = subprocess.run(
            [
                *COMPOSE,
                "exec",
                "-T",
                "loadgen",
                "python",
                "-m",
                "blastradius.loadgen",
                "run",
                "--rate",
                str(rate),
                "--duration",
                str(warmup_s + duration_s),
                "--seed",
                str(seed),
                "--out",
                f"/out/{loadgen_name}",
            ],
            capture_output=True,
            text=True,
        )
    finally:
        rec.stop()
    (out / "loadgen_stdout.json").write_text(proc.stdout)
    if proc.returncode != 0:
        (out / "loadgen_stderr.txt").write_text(proc.stderr)
        raise SystemExit(f"loadgen failed: {proc.stderr[-500:]}")
    after = hostmon.container_states()
    problems = hostmon.state_problems(before, after)
    (out / "container_states.json").write_text(
        json.dumps(
            {
                "before": [asdict(s) for s in before],
                "after": [asdict(s) for s in after],
                "problems": problems,
            },
            indent=2,
        )
        + "\n"
    )

    src = Path("out/loadgen") / loadgen_name
    shutil.copyfile(src, out / "requests.csv.gz")
    records = read_records(out / "requests.csv.gz")
    t0 = min(r.planned_ts for r in records)
    window = (t0 + warmup_s, t0 + warmup_s + duration_s)

    time.sleep(EXPORT_WAIT_S)
    spans = export_traces(window[0] - 5, window[1] + 20, rate, out / "traces.jsonl.gz")

    vm = hostmon.parse_vmstat_timed((out / "vmstat.txt").read_text().splitlines())
    stats = hostmon.read_stats_csv(out / "docker_stats.csv")
    peaks = json.loads((out / "memory_peak.json").read_text())
    summary = analyse(records, spans, vm, stats, peaks, window, problems)
    summary["meta"] = meta
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (out / "report.md").write_text(render_report(meta, summary))
    print(f"{out}: {'PASS' if summary['passed'] else 'FAIL'}")
    return out, summary


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.baseline")
    parser.add_argument("--rate", type=float, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--warmup", type=float, default=WARMUP_S)
    parser.add_argument("--duration", type=float, default=DURATION_S)
    parser.add_argument("--root", type=Path, default=Path("out/baseline"))
    args = parser.parse_args()
    run(args.rate, args.seed, args.label, args.warmup, args.duration, args.root)


if __name__ == "__main__":
    main()
