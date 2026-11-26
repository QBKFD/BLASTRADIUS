from __future__ import annotations

import pytest

from blastradius.loadgen.runner import RequestRecord
from blastradius.scripts import noise
from blastradius.scripts.calibrate_checker import iterations_for_target, measure_ms
from blastradius.scripts.capacity import (
    StepResult,
    load_rate,
    saturation_rate,
    saturation_reasons,
    step_result,
)


def test_calibration_converges_on_linear_cost() -> None:
    iterations, median = iterations_for_target(lambda n: n * 0.00025)  # 4 us per 16 iter
    assert iterations == 20000
    assert median == pytest.approx(5.0)


def test_measure_ms_runs() -> None:
    assert measure_ms(10, repeats=5) >= 0


def _step(rate, p95, err=0.0, lag=5.0) -> StepResult:
    return StepResult(rate, 100, p95, err, lag, 0)


def test_saturation_rules() -> None:
    base = 320.0
    assert saturation_reasons(_step(10, 600), base) == []
    assert saturation_reasons(_step(10, 641), base) == ["p95 above twice the 5 rps value"]
    assert saturation_reasons(_step(10, 300, err=0.011), base) == ["5xx or unanswered above 1%"]
    assert saturation_reasons(_step(10, 300, lag=51), base) == ["loadgen p99 lag above 50 ms"]


def test_saturation_rate_is_lowest_failing_step() -> None:
    steps = [_step(5, 320), _step(10, 330), _step(20, 350), _step(40, 900), _step(80, 300)]
    assert saturation_rate(steps) == 40
    assert saturation_rate(steps[:3]) is None


@pytest.mark.parametrize(("sat", "rate"), [(40, 20), (80, 40), (5, 2), (25, 12)])
def test_load_rate_is_half_rounded_down(sat, rate) -> None:
    assert load_rate(sat) == rate


def _rec(status: str, latency: float | None = 300.0, lag_s: float = 0.001) -> RequestRecord:
    sent = None if status == "overflow" else 100.0 + lag_s
    return RequestRecord("r", 100.0, sent, latency, status, "c", "p", "benign")


def test_step_result_counts_unanswered_as_errors() -> None:
    records = [_rec("200")] * 95 + [_rec("503")] * 2 + [_rec("timeout", None)] * 2
    records += [_rec("overflow", None)]
    result = step_result(10, records)
    assert result.requests == 100
    assert result.error_5xx_rate == pytest.approx(0.05)
    assert result.unanswered == 3
    assert result.p95_ms == 300.0
    assert result.lag_p99_ms == pytest.approx(1.0)


def test_window_percentiles_and_variation() -> None:
    samples = [(float(t), 10.0 + (t // 60)) for t in range(0, 600)]
    windows = noise.window_percentiles(samples, 0.0, 600.0)
    assert len(windows) == 10
    assert [w["p50"] for w in windows] == [10.0 + i for i in range(10)]
    var = noise.variation(windows)
    assert var["p50"]["variance"] == pytest.approx(9.1666, rel=1e-3)
    assert var["p50"]["cv"] == pytest.approx((9.1666**0.5) / 14.5, rel=1e-3)


def test_parse_vmstat_steal_with_timestamp_prefix() -> None:
    # procps 4 adds a "gu" column after "st"; the parser finds "st" from the header.
    lines = [
        "procs -----memory----- ---swap-- -----io---- -system-- -------cpu-------",
        "ts r b swpd free buff cache si so bi bo in cs us sy id wa st gu",
        "2026-01-01T00:00:01Z 1 0 0 812345 12345 456789 0 0 1 2 100 200 5 2 90 0 3 0",
        "2026-01-01T00:00:02Z 0 0 0 812345 12345 456789 0 0 1 2 100 200 5 2 85 0 8 0",
    ]
    assert noise.parse_vmstat_steal(lines) == [3.0, 8.0]


def test_trace_completeness() -> None:
    assert noise.trace_completeness({"a", "b"}, {"a", "b", "c"}) == 1.0
    assert noise.trace_completeness({"a", "b"}, {"a"}) == 0.5
