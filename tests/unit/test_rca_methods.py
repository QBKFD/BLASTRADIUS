"""Rule baseline and statistical method on synthetic recordings, one per fault
plus a control. These check that the methods do what they are written to do on
data shaped like FAULTS.md; they are not accuracy results."""

from __future__ import annotations

from pathlib import Path

import pytest

from blastradius.rca import rules, statistical
from blastradius.rca.recording import APP_ONLY, FULL, load_incident_time, load_view
from blastradius.rca.types import (
    CANDIDATE_COMPONENTS,
    FAULT_TYPES,
    NO_FAULT,
    Candidate,
    Diagnosis,
)

METHODS = {"rules": rules.diagnose, "statistical": statistical.diagnose}
EXPECTED = {
    "F1": ("mock_llm", "error_responses"),
    "F2": ("redis", "unavailable"),
    "F3": ("mock_llm", "rate_limited"),
    "F4": ("checker", "cpu_saturation"),
    "F5": ("checker", "unavailable"),
    "F6": ("checker", "misconfiguration"),
    "none": ("none", "none"),
}
# Decided behaviour (D-142, accepted 2026-11-29): without container data there is
# no CPU evidence, so both methods type a latency rise as added_latency. The
# component is right; the pair differs from the F4 ground truth by design.
EXPECTED_APP_ONLY = EXPECTED | {"F4": ("checker", "added_latency")}


def _run(method: str, run_dir: Path, kind: str, cut_s: float = 120.0) -> Diagnosis:
    view = load_view(run_dir, kind, cut_s=cut_s)
    return METHODS[method](view, load_incident_time(run_dir))


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("fault_id", list(EXPECTED))
def test_full_view_top1_pair(recordings: dict[str, Path], method: str, fault_id: str) -> None:
    d = _run(method, recordings[fault_id], FULL)
    assert (d.top.component, d.top.fault_type) == EXPECTED[fault_id], d.evidence


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("fault_id", list(EXPECTED))
def test_app_only_view_top1_pair(recordings: dict[str, Path], method: str, fault_id: str) -> None:
    d = _run(method, recordings[fault_id], APP_ONLY)
    assert (d.top.component, d.top.fault_type) == EXPECTED_APP_ONLY[fault_id], d.evidence


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("cut_s", [15.0, 30.0, 60.0])
def test_short_cuts_return_valid_diagnoses(
    recordings: dict[str, Path], method: str, cut_s: float
) -> None:
    for run_dir in recordings.values():
        for kind in (FULL, APP_ONLY):
            d = _run(method, run_dir, kind, cut_s)
            assert all(c.component in CANDIDATE_COMPONENTS for c in d.candidates)
            assert all(c.fault_type in FAULT_TYPES for c in d.candidates)


@pytest.mark.parametrize("method", METHODS)
def test_methods_are_pure(recordings: dict[str, Path], method: str) -> None:
    run_dir = recordings["F3"]
    view = load_view(run_dir, FULL)
    inc = load_incident_time(run_dir)
    first = METHODS[method](view, inc)
    assert METHODS[method](view, inc) == first
    assert view == load_view(run_dir, FULL)


def test_statistical_puts_gateway_after_its_anomalous_callee(recordings) -> None:
    d = _run("statistical", recordings["F2"], FULL)
    comps = d.components()
    assert comps[0] == "redis"
    assert comps.index("gateway") < comps.index("none")  # gateway is anomalous too
    assert d.evidence["gateway"]["score"] >= statistical.StatParams().z_threshold


def test_statistical_ignores_traffic_drops_at_callees(recordings) -> None:
    # F6: mock_llm traffic falls to about 0, which is not scored.
    d = _run("statistical", recordings["F6"], FULL)
    assert Candidate("mock_llm", "unavailable") not in d.candidates[: d.candidates.index(NO_FAULT)]


def test_statistical_threshold_is_a_parameter(recordings) -> None:
    run_dir = recordings["F1"]
    view = load_view(run_dir, FULL)
    d = statistical.diagnose(
        view, load_incident_time(run_dir), statistical.StatParams(z_threshold=1e9)
    )
    assert d.top == NO_FAULT


def test_rule_thresholds_are_parameters(recordings) -> None:
    run_dir = recordings["F6"]
    view = load_view(run_dir, FULL)
    strict = rules.RuleParams(share_rise=2.0)  # no share can rise by more than 1
    assert rules.diagnose(view, load_incident_time(run_dir), strict).top == NO_FAULT


# Rule logic on hand-made feature values.

P = rules.RuleParams()


def _types(fb: dict, fw: dict, has_server: bool = True) -> list[str]:
    return [t for _, t, _ in rules.component_rules(fb, fw, P, has_server)]


def test_rule_latency_typed_by_container_cpu() -> None:
    fb = {"latency_p50": 0.005, "d_cpu": 3.0}
    assert _types(fb, {"latency_p50": 0.02, "d_cpu": 99.0}) == ["cpu_saturation"]
    assert _types(fb, {"latency_p50": 0.02, "d_cpu": 3.5}) == ["added_latency"]
    assert _types({"latency_p50": 0.005}, {"latency_p50": 0.02}) == ["added_latency"]
    assert _types(fb, {"latency_p50": 0.005, "d_cpu": 99.0}) == ["cpu_saturation"]


def test_rule_unavailable_needs_the_callee_to_stop_serving() -> None:
    fb = {"conn_err_share": 0.0, "served_ratio": 1.0}
    assert _types(fb, {"conn_err_share": 0.9, "served_ratio": 0.0}) == ["unavailable"]
    assert _types(fb, {"conn_err_share": 0.9, "served_ratio": 0.9}) == []
    # No server spans at all (redis): connection errors are enough.
    assert _types({"conn_err_share": 0.0}, {"conn_err_share": 0.9}, has_server=False) == [
        "unavailable"
    ]
    # Metric series stop, or the container disappears.
    assert _types({"m_present": 1.0}, {"m_present": 0.0}) == ["unavailable"]
    assert _types({"d_present": 1.0}, {"d_present": 0.0}) == ["unavailable"]


def test_rule_misconfiguration_only_without_errors() -> None:
    fb = {"attr:v=block": 0.05, "err5xx_share": 0.0}
    assert _types(fb, {"attr:v=block": 1.0, "err5xx_share": 0.0}) == ["misconfiguration"]
    assert _types(fb, {"attr:v=block": 1.0, "err5xx_share": 0.9}) == ["error_responses"]


def test_rules_blame_gateway_only_when_no_callee_rule_fires(recordings) -> None:
    # F1: the gateway's own 5xx rule fires, but mock_llm is checked first.
    d = _run("rules", recordings["F1"], FULL)
    assert "error_responses" in [t for t, _ in d.evidence["gateway"]]
    assert "gateway" not in d.components()


# Statistical helpers.


def test_type_scores_resolve_latency() -> None:
    t = 3.0
    assert statistical.type_scores({"latency_p50": 10.0}, t) == {"added_latency": 10.0}
    assert statistical.type_scores({"latency_p50": 10.0, "d_cpu": 50.0}, t) == {
        "cpu_saturation": 50.0
    }
    assert statistical.type_scores({"latency_p50": 10.0, "d_cpu": 1.0}, t) == {
        "cpu_saturation": 1.0,
        "added_latency": 10.0,
    }
    assert statistical.type_scores({"attr:x=y": 4.0}, t) == {"misconfiguration": 4.0}


def test_rates_are_not_scored() -> None:
    for name in ("served_rate", "calls_rate", "m_rate"):
        assert statistical.spec(name) is None


def test_bins_drop_short_last_bin() -> None:
    p = statistical.StatParams()
    assert statistical.bins(0.0, 25.0, p) == [(0.0, 10.0), (10.0, 20.0), (20.0, 25.0)]
    assert statistical.bins(0.0, 24.0, p) == [(0.0, 10.0), (10.0, 20.0)]


def test_diagnosis_rejects_duplicates_and_bad_labels() -> None:
    with pytest.raises(ValueError):
        Diagnosis((NO_FAULT, NO_FAULT))
    with pytest.raises(ValueError):
        Candidate("checker", "none")
    with pytest.raises(ValueError):
        Candidate("host", "cpu_saturation")
    d = Diagnosis((Candidate("checker", "unavailable"), Candidate("checker", "added_latency")))
    assert d.components() == ["checker"]
