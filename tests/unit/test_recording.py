"""Recording loader, RCA views, topology and features."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import fakeredis
import httpx
import pytest
import yaml
from google.protobuf.json_format import MessageToDict
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor

from blastradius.gateway.app import GatewayDeps, GatewaySettings, create_app
from blastradius.loadgen.runner import read_records, write_records
from blastradius.rca import rules, statistical, topology
from blastradius.rca.features import Evidence, _increments, call_outcome
from blastradius.rca.recording import (
    APP_ONLY,
    FULL,
    NEVER_IN_VIEW,
    Series,
    View,
    load_ground_truth,
    load_incident_time,
    load_spans,
    load_view,
    parse_utc,
    series_from_prometheus,
    spans_from_otlp,
    visible_at,
)

REPO = Path(__file__).resolve().parents[2]
LAYOUT = {
    "manifest.json",
    "incident.json",
    "traces.jsonl.gz",
    "metrics.json.gz",
    "host_vmstat.csv",
    "docker_stats.csv",
    "requests.csv.gz",
    "ground_truth.json",
    "injector.log",
}
FAULT_NAMES = (
    "llm_outage_503",
    "redis_down",
    "llm_rate_limit_429",
    "checker_cpu_pressure",
    "checker_crash",
    "checker_bad_config",
)


def test_synthetic_run_has_plan_layout(recordings: dict[str, Path]) -> None:
    for run_dir in recordings.values():
        assert {p.name for p in run_dir.iterdir()} == LAYOUT
        assert run_dir.name.startswith("r_")
        # The loadgen log is written by the real writer and still has prompt columns.
        assert read_records(run_dir / "requests.csv.gz")[0].prompt_label in ("benign", "malicious")


def test_incident_time_is_inject_confirmed_at(recordings: dict[str, Path]) -> None:
    for run_dir in recordings.values():
        gt = load_ground_truth(run_dir)
        assert load_incident_time(run_dir) == pytest.approx(parse_utc(gt["inject_confirmed_at"]))


def test_views_never_read_ground_truth_or_injector_log(
    recordings: dict[str, Path], tmp_path: Path
) -> None:
    for fault_id, src in recordings.items():
        run_dir = tmp_path / src.name
        run_dir.mkdir()
        for p in src.iterdir():
            (run_dir / p.name).write_bytes(p.read_bytes())
        for name in NEVER_IN_VIEW:
            os.chmod(run_dir / name, 0)  # any read would raise
        try:
            for kind in (FULL, APP_ONLY):
                text = repr(load_view(run_dir, kind, cut_s=None))
                assert all(name not in text for name in FAULT_NAMES)
                assert src.name not in text  # no manifest field besides settle_end
                if fault_id != "none":
                    assert f"'{fault_id}'" not in text
        finally:
            for name in NEVER_IN_VIEW:
                os.chmod(run_dir / name, 0o644)


def test_app_only_view_has_no_up_scrape_docker_or_vmstat(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F5"]
    full = load_view(run_dir, FULL)
    app = load_view(run_dir, APP_ONLY)
    assert any(s.name == "up" for s in full.series)
    assert any(s.name.startswith("scrape_") for s in full.series)
    assert full.docker and full.vmstat
    assert not any(s.name == "up" or s.name.startswith("scrape_") for s in app.series)
    assert {s.labels["job"] for s in app.series} == {"gateway", "checker", "mock_llm"}
    assert app.docker is None and app.vmstat is None
    assert app.spans == full.spans and app.requests == full.requests


def test_views_drop_prompt_columns(recordings: dict[str, Path]) -> None:
    view = load_view(recordings["none"], FULL)
    row = view.requests[0]
    assert not hasattr(row, "prompt_id") and not hasattr(row, "prompt_label")


def test_cut_keeps_only_what_was_observable(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F1"]
    inc = load_incident_time(run_dir)
    whole = load_view(run_dir, FULL, cut_s=None)
    v = load_view(run_dir, FULL, cut_s=15)
    assert v.end == pytest.approx(inc + 15)
    assert len(v.spans) < len(whole.spans)
    assert max(s.end for s in v.spans) <= inc + 15
    assert max(p[0] for s in v.series for p in s.samples) <= inc + 15
    assert max(r.visible_ts for r in v.requests) <= inc + 15
    assert max(d.ts for d in v.docker) <= inc + 15
    assert v == whole.cut(inc + 15)
    with pytest.raises(ValueError):
        v.cut(inc + 30)


def test_default_view_is_cut_at_120_s(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F2"]
    assert load_view(run_dir, FULL).end == pytest.approx(load_incident_time(run_dir) + 120)


def test_duplicate_trace_lines_are_kept_once(recordings: dict[str, Path], tmp_path: Path) -> None:
    src = recordings["none"] / "traces.jsonl.gz"
    lines = gzip.decompress(src.read_bytes()).decode().splitlines()
    dup = tmp_path / "traces.jsonl.gz"
    dup.write_bytes(gzip.compress(("\n".join(lines + lines[:50]) + "\n").encode()))
    assert len(load_spans(dup)) == len(load_spans(src))


def test_string_enums_and_bare_resource_spans() -> None:
    payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "checker"}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": "t",
                                "spanId": "s",
                                "name": "POST /classify",
                                "kind": "SPAN_KIND_SERVER",
                                "startTimeUnixNano": "1000000000",
                                "endTimeUnixNano": "1500000000",
                                "status": {"code": "STATUS_CODE_ERROR", "message": "boom"},
                            }
                        ]
                    }
                ],
            }
        ]
    }
    (sp,) = spans_from_otlp(payload)
    assert (sp.service, sp.kind, sp.status, sp.duration) == ("checker", "server", "error", 0.5)


def test_prometheus_responses_are_merged() -> None:
    a = {"data": {"resultType": "matrix", "result": [_res("up", 1, [[10, "1"]])]}}
    b = {"data": {"resultType": "matrix", "result": [_res("up", 1, [[15, "0"]])]}}
    (s,) = series_from_prometheus([a, b])
    assert s.labels == {"job": "j1"} and s.samples == ((10.0, 1.0), (15.0, 0.0))
    with pytest.raises(ValueError):
        series_from_prometheus({"data": {"resultType": "vector", "result": []}})


def _res(name: str, job: int, values: list) -> dict:
    return {"metric": {"__name__": name, "job": f"j{job}"}, "values": values}


def test_counter_increments_handle_reset_and_birth() -> None:
    s = Series("x_total", {}, ((0.0, 5.0), (5.0, 7.0), (10.0, 2.0), (15.0, 4.0)))
    assert _increments(s, born_after=100.0) == [(5.0, 2.0), (10.0, 2.0), (15.0, 2.0)]
    born = Series("x_total", {}, ((20.0, 3.0), (25.0, 4.0)))
    assert _increments(born, born_after=10.0) == [(20.0, 3.0), (25.0, 1.0)]


def test_topology_matches_deploy_config() -> None:
    proxies = json.loads((REPO / "deploy" / "toxiproxy.json").read_text())
    upstream = {int(p["listen"].rsplit(":", 1)[1]): p["upstream"].split(":")[0] for p in proxies}
    for port, component in topology.TARGET_PORTS.items():
        assert upstream[port] == component
    s = GatewaySettings()
    assert topology.client_target({"http.url": s.checker_url + "/classify"}) == "checker"
    assert topology.client_target({"http.url": s.llm_url + "/v1/messages"}) == "mock_llm"
    assert topology.TARGET_PORTS[s.redis_port] == "redis"
    prom = yaml.safe_load((REPO / "deploy" / "prometheus.yml").read_text())
    assert {j["job_name"] for j in prom["scrape_configs"]} == set(topology.JOBS.values())
    assert topology.container_component("blastradius-mock_llm-1") == "mock_llm"
    assert topology.container_component("redis") == "redis"
    assert topology.container_component("blastradius-jaeger-1") is None


def test_real_gateway_spans_parse_to_targets_and_outcomes(span_capture) -> None:
    """Spans from the instrumented gateway, encoded as OTLP JSON, resolve to the
    right callee and outcome. Guards the synthetic span shapes against drift."""
    cap = span_capture("gateway")
    RedisInstrumentor().instrument(tracer_provider=cap.provider)
    script = iter(["ok", "refused", "timeout", "429"])
    state = {"mode": "ok"}

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/classify":
            if state["mode"] == "refused":
                raise httpx.ConnectError("refused")
            if state["mode"] == "timeout":
                raise httpx.ReadTimeout("slow")
            return httpx.Response(200, json={"verdict": "allow", "score": 0.1})
        if state["mode"] == "429":
            return httpx.Response(429, headers={"retry-after": "1"}, json={})
        return httpx.Response(200, json={"content": [], "usage": {}})

    async def run() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        HTTPXClientInstrumentor.instrument_client(http, tracer_provider=cap.provider)

        async def no_sleep(_: float) -> None:
            return None

        app = create_app(
            GatewaySettings(),
            deps=GatewayDeps(redis=fakeredis.FakeAsyncRedis(), http=http),
            provider=cap.provider,
            sleep=no_sleep,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as c:
            for mode in script:
                state["mode"] = mode
                await c.post("/v1/chat", json={"client_id": "c", "prompt": "p"})

    try:
        asyncio.run(run())
    finally:
        RedisInstrumentor().uninstrument()
    payload = MessageToDict(encode_spans(cap.spans()))
    spans = spans_from_otlp(payload)
    seen = [
        (topology.client_target(s.attributes), call_outcome(s)) for s in spans if s.kind == "client"
    ]
    assert seen.count(("redis", "ok")) == 4
    assert ("checker", "conn_error") in seen
    assert ("checker", "timeout") in seen
    assert seen.count(("mock_llm", "throttled")) == 3
    assert ("mock_llm", "ok") in seen
    server = [s for s in spans if s.kind == "server"]
    assert {s.attributes["gateway.decision"] for s in server} == {"allowed", "blocked", "error"}
    # Exclusive time is computable on these spans.
    view = View(FULL, max(s.end for s in spans), tuple(spans), (), (), None, None)
    ev = Evidence(view)
    assert len(ev.excl["gateway"].events) == 4


# RECORDING_FORMAT.md (D-147)


def test_traces_hold_one_trace_per_line(recordings: dict[str, Path]) -> None:
    lines = gzip.decompress((recordings["F3"] / "traces.jsonl.gz").read_bytes()).splitlines()
    ids = [
        {
            sp["traceId"]
            for rs in json.loads(line)["result"]["resourceSpans"]
            for ss in rs["scopeSpans"]
            for sp in ss["spans"]
        }
        for line in lines
    ]
    assert all(len(i) == 1 for i in ids)
    assert len({next(iter(i)) for i in ids}) == len(lines)


def test_manifest_has_phases_and_trace_completeness(recordings: dict[str, Path]) -> None:
    m = json.loads((recordings["none"] / "manifest.json").read_text())
    tc = m["trace_completeness"]
    assert tc["ratio"] == pytest.approx(tc["traces"] / tc["loadgen_requests"])
    assert tc["below_threshold"] is False and m["flags"] == []
    assert m["phases"]["run_start"] < m["phases"]["settle_end"] < m["phases"]["export_end"]
    text = json.dumps(m)
    assert all(name not in text for name in FAULT_NAMES)


def test_metrics_are_raw_samples_and_a_killed_target_is_a_gap(
    recordings: dict[str, Path],
) -> None:
    payload = json.loads(gzip.decompress((recordings["F5"] / "metrics.json.gz").read_bytes()))
    assert isinstance(payload, list) and len(payload) > 1
    view = load_view(recordings["F5"], FULL)
    inc = load_incident_time(recordings["F5"])
    up = next(s for s in view.series if s.name == "up" and s.labels["job"] == "checker")
    # Real scrape times, not a step grid.
    assert len({round(ts % 5.0, 3) for ts, _ in up.samples}) > 1
    during = [v for ts, v in up.samples if inc + 1 < ts < inc + 110]
    assert during and set(during) == {0.0}
    checker_app = [
        s
        for s in view.series
        if s.labels.get("job") == "checker" and s.name != "up" and not s.name.startswith("scrape_")
    ]
    assert checker_app
    for s in checker_app:
        assert not [ts for ts, _ in s.samples if inc + 1 < ts < inc + 110]


def test_stopped_containers_are_listed_as_exited(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F2"]
    inc = load_incident_time(run_dir)
    view = load_view(run_dir, FULL)
    rows = [d for d in view.docker if d.container == "blastradius-redis-1" and d.ts > inc + 1]
    assert rows and {d.state for d in rows} == {"exited"}
    assert all(d.cpu_pct is None and d.mem_bytes is None for d in rows)
    ev = Evidence(view)
    assert ev.features("redis", inc, view.end)["d_present"] == 0.0
    assert ev.features("checker", inc, view.end)["d_present"] == 1.0


def test_visible_at_rules() -> None:
    assert visible_at(10.0, 10.1, 200.0, "200") == pytest.approx(10.3)
    assert visible_at(10.0, 10.1, 900.0, "error:ConnectError") == pytest.approx(11.0)
    assert visible_at(10.0, 10.1, 14_000.0, "timeout", timeout_s=15.0) == pytest.approx(25.1)
    assert visible_at(10.0, None, None, "overflow") == 10.0


def test_timeout_rows_use_manifest_timeout(recordings: dict[str, Path], tmp_path: Path) -> None:
    src = recordings["none"]
    run_dir = tmp_path / src.name
    shutil.copytree(src, run_dir)
    records = read_records(run_dir / "requests.csv.gz")
    inc = load_incident_time(run_dir)
    i = next(n for n, r in enumerate(records) if r.sent_ts > inc + 5)
    records[i] = replace(records[i], status="timeout", latency_ms=50.0)
    write_records(records, run_dir / "requests.csv.gz")
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["loadgen_timeout_s"] = 20.0
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    whole = load_view(run_dir, FULL, cut_s=None)
    row = next(r for r in whole.requests if r.request_id == records[i].request_id)
    assert row.visible_ts == pytest.approx(records[i].sent_ts + 20.0)
    assert row not in whole.cut(records[i].sent_ts + 19.0).requests
    assert row in whole.cut(records[i].sent_ts + 20.5).requests


def test_view_carries_settle_end_and_methods_clip_it(recordings: dict[str, Path]) -> None:
    run_dir = recordings["none"]
    settle = json.loads((run_dir / "manifest.json").read_text())["phases"]["settle_end"]
    view = load_view(run_dir, FULL)
    assert view.settle_end == settle
    assert view.start < settle == view.analysis_start
    inc = load_incident_time(run_dir)
    p = statistical.StatParams(baseline_s=1e6)
    d = statistical.diagnose(view, inc, p)
    usable = inc - p.gap_s - settle
    assert d.evidence["bins"]["baseline"] == int(usable // p.bin_s) + (
        usable % p.bin_s >= p.min_bin_fraction * p.bin_s
    )
    assert rules.diagnose(view, inc, rules.RuleParams(baseline_s=1e6)).top.component == "none"
