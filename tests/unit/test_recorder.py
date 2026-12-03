from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from blastradius.experiment import recorder
from blastradius.experiment.monitors import parse_stats


def _trace(tid: str, service: str = "gateway", kind=2, name: str = "POST /v1/chat") -> dict:
    return {
        "result": {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [{"key": "service.name", "value": {"stringValue": service}}]
                    },
                    "scopeSpans": [
                        {
                            "spans": [
                                {"traceId": tid, "spanId": "s" + tid, "name": name, "kind": kind}
                            ]
                        }
                    ],
                }
            ]
        }
    }


def _merge(*payloads: dict) -> dict:
    return {
        "result": {"resourceSpans": [rs for p in payloads for rs in p["result"]["resourceSpans"]]}
    }


class FakeJaeger:
    """Traces at given start times; find returns at most `limit` of them."""

    def __init__(self, starts: dict[str, float]) -> None:
        self.starts = starts
        self.find_calls: list[tuple] = []
        self.get_calls: list[str] = []

    def find_raw(self, service: str, a: float, b: float, limit: int) -> dict:
        self.find_calls.append((service, a, b, limit))
        ids = sorted(t for t, s in self.starts.items() if a <= s < b)[:limit]
        return _merge(*(_trace(t) for t in ids)) if ids else {"result": {"resourceSpans": []}}

    def get_raw(self, tid: str) -> dict:
        self.get_calls.append(tid)
        return _trace(tid)


def test_list_trace_ids_splits_windows_that_hit_the_limit() -> None:
    starts = {f"t{i:03d}": 100 + i * 0.01 for i in range(50)}  # 50 traces in 0.5 s
    jaeger = FakeJaeger(starts)
    ids = recorder.list_trace_ids(jaeger.find_raw, "gateway", 100, 110, window_s=10, limit=20)
    assert ids == set(starts)
    assert any(b - a < 10 for _, a, b, _ in jaeger.find_calls)


def test_list_trace_ids_raises_if_window_cannot_shrink() -> None:
    starts = {f"t{i}": 100.0 for i in range(30)}
    jaeger = FakeJaeger(starts)
    with pytest.raises(recorder.TraceListError):
        recorder.list_trace_ids(
            jaeger.find_raw, "gateway", 100, 101, window_s=1, limit=10, min_window_s=0.25
        )


def test_export_traces_one_per_line_each_fetched_once(tmp_path: Path) -> None:
    starts = {f"t{i:02d}": 100 + i for i in range(25)}
    jaeger = FakeJaeger(starts)
    path = tmp_path / "traces.jsonl.gz"
    n = recorder.export_traces(jaeger.find_raw, jaeger.get_raw, 100, 125, path)
    lines = gzip.decompress(path.read_bytes()).decode().splitlines()
    assert n == 25 == len(lines)
    assert sorted(jaeger.get_calls) == sorted(starts)  # three services listed, one fetch each
    first = json.loads(lines[0])
    assert list(first) == ["result"] and "resourceSpans" in first["result"]
    assert recorder.gateway_server_trace_ids(path) == set(starts)


def test_gateway_server_ids_ignore_client_and_other_services(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl.gz"
    with gzip.open(path, "wt") as f:
        f.write(json.dumps(_trace("a")) + "\n")
        f.write(json.dumps(_trace("b", kind=3)) + "\n")
        f.write(json.dumps(_trace("c", service="checker")) + "\n")
        f.write(json.dumps(_trace("d", kind="SPAN_KIND_SERVER")) + "\n")
    assert recorder.gateway_server_trace_ids(path) == {"a", "d"}


def test_trace_completeness_flag() -> None:
    ok = recorder.trace_completeness(995, 1000)
    assert ok["ratio"] == 0.995 and not ok["below_threshold"]
    bad = recorder.trace_completeness(989, 1000)
    assert bad["below_threshold"] and bad["threshold"] == 0.99


def test_metric_windows_cover_without_overlap() -> None:
    windows = recorder.metric_windows(1000.0, 1700.5, 300.0)
    assert windows == [(1300.0, 300000), (1600.0, 300000), (1700.5, 100500)]
    ends = [t for t, _ in windows]
    starts = [1000.0, *ends[:-1]]
    assert all(abs((e - s) * 1000 - r) < 1 for (e, r), s in zip(windows, starts, strict=True))


def test_export_metrics_raw_windows(tmp_path: Path) -> None:
    calls = []

    def query(expr: str, t: float) -> dict:
        calls.append((expr, t))
        return {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [
                    {
                        "metric": {"__name__": "up", "job": "checker"},
                        "values": [[t - 5, "1"], [t, "0"]],
                    }
                ],
            },
        }

    path = tmp_path / "metrics.json.gz"
    info = recorder.export_metrics(query, 0.0, 600.0, path)
    assert calls == [('{__name__=~".+"}[300000ms]', 300.0), ('{__name__=~".+"}[300000ms]', 600.0)]
    assert info == {"windows": 2, "series": 1, "samples": 4}
    data = json.loads(gzip.decompress(path.read_bytes()))
    assert isinstance(data, list) and data[0]["data"]["resultType"] == "matrix"
    assert recorder.up_samples(path) == {
        "checker": [(295.0, 1.0), (300.0, 0.0), (595.0, 1.0), (600.0, 0.0)]
    }


def test_export_metrics_rejects_non_matrix(tmp_path: Path) -> None:
    def query(expr, t):
        return {"status": "success", "data": {"resultType": "vector", "result": []}}

    with pytest.raises(RuntimeError):
        recorder.export_metrics(query, 0.0, 10.0, tmp_path / "m.json.gz")


def test_vmstat_csv_named_columns_first_line_dropped() -> None:
    lines = [
        "1.0 procs -----------memory---------- ---swap-- -----io---- -system-- -------cpu-------",
        "1.0  r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa st gu",
        "1.1  1  0      0 100000   2000  30000    0    0    50    60  500  900  9  3 87  1  0  0",
        "2.1  0  0      0 100000   2000  30000    0    0     0     4  400  800  2  1 97  0  1  0",
        "3.1  1  0      0 100000   2000  30000    0    0     0     0  410  810  3  1 96  0  0  0",
    ]
    out = recorder.vmstat_csv(lines).splitlines()
    assert out[0] == "ts,r,b,swpd,free,buff,cache,si,so,bi,bo,in,cs,us,sy,id,wa,st,gu"
    assert [row.split(",")[0] for row in out[1:]] == ["2.1", "3.1"]
    assert out[1].split(",")[17] == "1"  # st


def test_docker_rows_include_stopped_containers() -> None:
    stats_lines = [
        '{"Name":"blastradius-gateway-1","CPUPerc":"12.50%","MemUsage":"50MiB / 256MiB"}',
        '{"Name":"other-thing-1","CPUPerc":"1%","MemUsage":"1MiB / 2MiB"}',
    ]
    stats = parse_stats(stats_lines)
    assert set(stats) == {"blastradius-gateway-1"}
    ps = ["blastradius-gateway-1\trunning", "blastradius-checker-1\texited"]
    anon = {"blastradius-gateway-1": 30 * 2**20, "blastradius-checker-1": 5}
    rows = recorder.merge_docker_sample(10.0, ps, stats, anon)
    text = recorder.docker_csv_header() + recorder.docker_csv_rows(rows)
    assert text.splitlines() == [
        "ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes,mem_anon_bytes",
        "10.000,blastradius-checker-1,exited,,,,",
        f"10.000,blastradius-gateway-1,running,12.50,{50 * 2**20},{256 * 2**20},{30 * 2**20}",
    ]


def test_running_container_missing_from_stats_has_empty_values() -> None:
    rows = recorder.merge_docker_sample(1.0, ["blastradius-redis-1\trunning"], {})
    assert rows[0].state == "running" and rows[0].mem_bytes is None


def test_manifest_guard() -> None:
    gt = {"fault_id": "F5", "fault_name": "checker_crash", "fault_type": "unavailable"}
    recorder.check_manifest_has_no_fault({"run_id": "r_1", "flags": []}, gt)
    with pytest.raises(ValueError):
        recorder.check_manifest_has_no_fault({"fault_id": "F5"}, gt)
    with pytest.raises(ValueError):
        recorder.check_manifest_has_no_fault({"note": "checker_crash"}, gt)
    control = {"fault_id": "none", "fault_name": "none", "fault_type": "none"}
    recorder.check_manifest_has_no_fault({"state": "none"}, control)


def test_config_hashes(tmp_path: Path) -> None:
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "compose.yaml").write_text("x")
    hashes = recorder.config_hashes(tmp_path)
    assert hashes["deploy/compose.yaml"] is not None and hashes["uv.lock"] is None


def test_monitor_ps_and_cgroup_parsing(tmp_path: Path) -> None:
    from blastradius.experiment.monitors import parse_ps, read_cgroup

    lines, ids = parse_ps(
        ["blastradius-gateway-1\trunning\tabc", "blastradius-redis-1\texited\tdef"]
    )
    assert lines == ["blastradius-gateway-1\trunning", "blastradius-redis-1\texited"]
    assert ids == {"blastradius-gateway-1": "abc"}
    scope = tmp_path / "docker-abc.scope"
    scope.mkdir()
    (scope / "cpu.stat").write_text(
        "usage_usec 10\nnr_periods 100\nnr_throttled 7\nthrottled_usec 350000\n"
    )
    (scope / "memory.events").write_text("low 0\nmax 2\noom 1\noom_kill 1\n")
    assert read_cgroup("abc", tmp_path) == {
        "nr_periods": 100, "nr_throttled": 7, "throttled_usec": 350000, "oom_kill": 1,
        "memory_current": None, "memory_max": None, "anon": None, "file": None,
        "slab_reclaimable": None, "slab_unreclaimable": None,
    }  # fmt: skip
    (scope / "memory.current").write_text("300\n")
    (scope / "memory.max").write_text("268435456\n")
    (scope / "memory.stat").write_text(
        "anon 100\nfile 150\nkernel 40\nslab_reclaimable 30\nslab_unreclaimable 5\n"
    )
    mem = read_cgroup("abc", tmp_path)
    assert (mem["memory_current"], mem["memory_max"], mem["anon"]) == (300, 268435456, 100)
    assert (mem["file"], mem["slab_reclaimable"], mem["slab_unreclaimable"]) == (150, 30, 5)
    (scope / "memory.max").write_text("max\n")
    assert read_cgroup("abc", tmp_path)["memory_max"] is None
    assert read_cgroup("missing", tmp_path) is None


def test_memory_fraction_prefers_cgroup_anon() -> None:
    """v0.2 recordings carry cgroup anon; the methods use it instead of docker
    stats memory, which includes reclaimable slab (D-168, D-174, D-175)."""
    from blastradius.rca.features import memory_fraction
    from blastradius.rca.recording import DockerRow

    mib = 2**20
    v01 = DockerRow(0.0, "blastradius-mock_llm-1", "running", 1.0, 250 * mib, 256 * mib)
    v02 = DockerRow(0.0, "blastradius-mock_llm-1", "running", 1.0, 250 * mib, 256 * mib, 60 * mib)
    assert memory_fraction(v01) == 250 / 256
    assert memory_fraction(v02) == 60 / 256
    assert memory_fraction(DockerRow(0.0, "x", "running", None, None, None)) is None


def test_loader_reads_mem_anon_column(tmp_path: Path) -> None:
    from blastradius.rca.recording import load_docker

    path = tmp_path / "docker_stats.csv"
    path.write_text(
        "ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes,mem_anon_bytes\n"
        "1.0,blastradius-worker-1,running,2.0,100,200,50\n"
        "2.0,blastradius-worker-1,exited,,,,\n"
    )
    rows = load_docker(path)
    assert rows[0].mem_anon_bytes == 50 and rows[1].mem_anon_bytes is None
    old = tmp_path / "old.csv"
    old.write_text("ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes\n1.0,x,running,1,2,3\n")
    assert load_docker(old)[0].mem_anon_bytes is None
