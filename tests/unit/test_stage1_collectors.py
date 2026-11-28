"""Unit tests for the stage 1 host-side collectors: hostmon, the D-101 calibration
rule and the baseline analysis. No docker; synthetic inputs only."""

from __future__ import annotations

import json

import pytest

from blastradius.jaeger import Span
from blastradius.loadgen.runner import RequestRecord
from blastradius.scripts import baseline, hostmon
from blastradius.scripts.calibrate_checker import (
    MEASURED,
    WARMUP,
    describe,
    measured_durations,
    select_candidate,
)

# --- hostmon -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("23.41MiB", round(23.41 * 2**20)),
        ("256MiB", 256 * 2**20),
        ("1.5GiB", 3 * 2**29),
        ("512kB", 512_000),
        ("0B", 0),
    ],
)
def test_parse_size(text, expected) -> None:
    assert hostmon.parse_size(text) == expected


def test_parse_size_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        hostmon.parse_size("lots")


def test_parse_docker_stats_line() -> None:
    line = json.dumps(
        {"Name": "blastradius-mock_llm-1", "CPUPerc": "1.61%", "MemUsage": "67.79MiB / 256MiB"}
    )
    row = hostmon.parse_docker_stats_line(10.0, line)
    assert row.name == "blastradius-mock_llm-1"
    assert row.cpu_pct == pytest.approx(1.61)
    assert row.mem_limit_bytes == 256 * 2**20
    assert hostmon.service_name(row.name) == "mock_llm"


def test_memory_summary_peak_limit_and_total() -> None:
    mib = 2**20
    rows = [
        hostmon.StatsRow(1.0, "blastradius-jaeger-1", 1.0, 100 * mib, 768 * mib),
        hostmon.StatsRow(1.0, "blastradius-redis-1", 1.0, 10 * mib, 128 * mib),
        hostmon.StatsRow(3.0, "blastradius-jaeger-1", 2.0, 300 * mib, 768 * mib),
        hostmon.StatsRow(3.0, "blastradius-redis-1", 1.0, 12 * mib, 128 * mib),
        hostmon.StatsRow(9.0, "blastradius-jaeger-1", 2.0, 700 * mib, 768 * mib),  # outside
    ]
    m = hostmon.memory_summary(rows, start=0.0, end=5.0)
    assert m["per_service"]["jaeger"]["peak_mib"] == pytest.approx(300)
    assert m["per_service"]["jaeger"]["peak_of_limit"] == pytest.approx(300 / 768)
    assert m["per_service"]["redis"]["mean_mib"] == pytest.approx(11)
    assert m["total_peak_mib"] == pytest.approx(312)


VMSTAT = """\
100.0 procs -----------memory---------- ---swap-- -----io---- -system-- -------cpu-------
100.0  r  b   swpd   free   buff  cache   si   so    bi    bo   in   cs us sy id wa st gu
100.1  1  0      0 5965100  59664 1461632    0    0    73   114  110    0  9  9 50  0  9  0
101.1  0  0      0 5964860  59664 1461752    0    0     0     4  791  932  1  0 97  0  2  0
102.1  0  0      0 5964860  59664 1461752    0    0     0     4  791  932  3  1 90  0  6  0
"""


def test_vmstat_timed_skips_header_and_since_boot_line() -> None:
    rows = hostmon.parse_vmstat_timed(VMSTAT.splitlines())
    assert [r.st for r in rows] == [2.0, 6.0]
    assert rows[0].ts == pytest.approx(101.1)
    s = hostmon.steal_summary(rows)
    assert s["steal_mean"] == pytest.approx(4.0)
    assert s["steal_max"] == 6.0
    assert hostmon.steal_summary(rows, start=102.0)["samples"] == 1
    assert hostmon.steal_summary(rows, start=200.0)["steal_mean"] is None


def _state(name, started="t0", restarts=0, oom=False, status="running"):
    return hostmon.ContainerState(name, "id-" + name, status, "healthy", started, restarts, oom, 0)


def test_state_problems() -> None:
    before = [_state("a"), _state("b"), _state("c"), _state("d")]
    after = [_state("a"), _state("b", started="t1"), _state("c", oom=True, status="exited")]
    problems = hostmon.state_problems(before, after)
    assert any(p.startswith("b: restarted") for p in problems)
    assert "c: OOM killed" in problems
    assert any(p.startswith("c: exited") for p in problems)
    assert "d: missing" in problems
    assert hostmon.state_problems(before, before) == []


def test_memory_peaks_reads_cgroup_files(tmp_path) -> None:
    scope = tmp_path / "docker-id-blastradius-jaeger-1.scope"
    scope.mkdir()
    (scope / "memory.peak").write_text(str(200 * 2**20) + "\n")
    (scope / "memory.max").write_text(str(800 * 2**20) + "\n")
    peaks = hostmon.memory_peaks([_state("blastradius-jaeger-1")], root=tmp_path)
    assert peaks["jaeger"]["peak_mib"] == pytest.approx(200)
    assert peaks["jaeger"]["peak_of_limit"] == pytest.approx(0.25)
    assert hostmon.memory_peaks([_state("blastradius-redis-1")], root=tmp_path) == {}


# --- calibration rule (D-101) ------------------------------------------------------


def test_select_candidate_closest_median() -> None:
    sel = select_candidate({1000: 2.0, 2000: 4.8, 3000: 5.3, 4000: 7.0})
    assert sel["chosen"] == 2000


def test_select_candidate_tie_takes_smaller() -> None:
    assert select_candidate({1000: 4.5, 2000: 5.5})["chosen"] == 1000


def test_select_candidate_stops_when_smallest_above_target() -> None:
    sel = select_candidate({500: 5.2, 1000: 6.0})
    assert sel["chosen"] is None
    assert "smallest" in sel["reason"]


def test_select_candidate_stops_when_largest_below_target() -> None:
    sel = select_candidate({500: 1.0, 8000: 4.9})
    assert sel["chosen"] is None
    assert "largest" in sel["reason"]


def test_measured_durations_drops_warmup_by_start_time() -> None:
    n = WARMUP + MEASURED
    spans = [(n - i, float(n - i)) for i in range(n)]  # reverse order of start
    got = measured_durations(spans)
    assert len(got) == MEASURED
    assert got[0] == float(WARMUP + 1)


def test_measured_durations_requires_exact_count() -> None:
    with pytest.raises(ValueError):
        measured_durations([(1, 1.0)] * (WARMUP + MEASURED + 1))


def test_describe() -> None:
    d = describe([float(x) for x in range(1, 101)])
    assert d["median_ms"] == pytest.approx(50.5)
    assert d["p95_ms"] == 95.0
    assert d["min_ms"] == 1.0


# --- baseline analysis --------------------------------------------------------------


def _span(service, name, kind, start_s, dur_ms, status="", **attrs) -> Span:
    start_ns = int(start_s * 1e9)
    return Span(
        service,
        "t" + str(start_s),
        service + str(start_s),
        "",
        name,
        kind,
        start_ns,
        start_ns + int(dur_ms * 1e6),
        status,
        attrs,
    )


def _records(n: int, start: float, step: float, status="200") -> list[RequestRecord]:
    return [
        RequestRecord(
            f"r{i}",
            start + i * step,
            start + i * step + 0.001,
            10.0,
            status,
            "client-00",
            "p1",
            "benign",
        )
        for i in range(n)
    ]


def _fixture(redis_503: int = 0):
    window = (1000.0, 1120.0)  # two 1-minute windows
    records = _records(240, 1000.0, 0.5)
    for r in records[:redis_503]:
        r.status = "503"
    records += _records(10, 900.0, 1.0)  # warm-up, not scored
    spans = []
    for r in records:
        t = r.planned_ts
        spans.append(
            _span("gateway", "POST /v1/chat", "2", t, 300.0, **{"gateway.request_id": r.request_id})
        )
        spans.append(_span("gateway", "INCRBY EXPIRE", "3", t, 1.0, **{"db.system": "redis"}))
        spans.append(_span("checker", "POST /classify", "2", t, 5.0))
        spans.append(_span("mock_llm", "POST /v1/messages", "2", t, 290.0))
    vm = [
        hostmon.VmstatRow(
            1000.0 + i,
            5,
            2,
            90,
            0,
            1.0 if i < 60 else 3.0,
        )
        for i in range(120)
    ]
    mib = 2**20
    stats = [
        hostmon.StatsRow(1000.0 + 2 * i, "blastradius-jaeger-1", 3.0, 200 * mib, 768 * mib)
        for i in range(60)
    ]
    return records, spans, vm, stats, window


def test_analyse_baseline_passes_on_clean_data() -> None:
    records, spans, vm, stats, window = _fixture()
    s = baseline.analyse(records, spans, vm, stats, None, window, [])
    assert s["requests"]["scored"] == 240
    assert s["services"]["checker"]["whole"]["p50"] == pytest.approx(5.0)
    assert len(s["services"]["gateway"]["windows"]) == 2
    assert s["services"]["gateway"]["variation"]["p95"]["cv"] == pytest.approx(0.0)
    assert s["redis"]["failure_rate"] == 0.0
    assert s["trace_completeness"]["all"] == 1.0
    assert s["steal"]["steal_mean"] == pytest.approx(2.0)
    assert s["steal"]["per_minute_mean"] == [pytest.approx(1.0), pytest.approx(3.0)]
    assert s["memory_docker_stats"]["per_service"]["jaeger"]["peak_mib"] == pytest.approx(200)
    assert s["passed"] is True


def test_analyse_redis_rule_fails_above_point_one_percent() -> None:
    records, spans, vm, stats, window = _fixture(redis_503=1)  # 1 of 240 = 0.42%
    s = baseline.analyse(records, spans, vm, stats, None, window, [])
    assert s["redis"]["gateway_503"] == 1
    assert s["checks"]["redis_failure_rate"]["pass"] is False
    assert s["passed"] is False


def test_analyse_flags_missing_traces_and_restarts() -> None:
    records, spans, vm, stats, window = _fixture()
    spans = [s for s in spans if not (s.name == "POST /v1/chat" and s.start_ns < 1010e9)]
    s = baseline.analyse(records, spans, vm, stats, None, window, ["gateway: restarted"])
    assert s["trace_completeness"]["all"] < 0.99
    assert s["checks"]["trace_completeness"]["pass"] is False
    assert s["checks"]["containers_stable"]["pass"] is False


def test_render_report_has_every_section() -> None:
    records, spans, vm, stats, window = _fixture()
    s = baseline.analyse(
        records,
        spans,
        vm,
        stats,
        {"jaeger": {"peak_mib": 210.0, "peak_of_limit": 0.27}},
        window,
        [],
    )
    meta = {
        "label": "session-1",
        "started_utc": "2026-11-28T00:00:00+00:00",
        "rate": 2,
        "seed": 1,
        "warmup_s": 60.0,
        "git_sha": "abc",
        "checker_cpu_iterations": 3000,
    }
    text = baseline.render_report(meta, s)
    for heading in (
        "## Checks",
        "## Latency per service",
        "### Per 1-minute window",
        "## CPU steal",
        "## Redis",
        "## Trace completeness",
        "## Memory per container",
    ):
        assert heading in text
    assert "PASS" in text
    assert chr(0x2014) not in text and chr(0x2013) not in text  # no em or en dashes
