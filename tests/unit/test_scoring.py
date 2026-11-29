"""Scorer and statistics. Synthetic recordings check the mechanics, not accuracy."""

from __future__ import annotations

import itertools
from dataclasses import replace
from pathlib import Path

import pytest

from blastradius.eval import scoring
from blastradius.eval.stats import holm, mcnemar_exact, paired_bootstrap_diff, wilson
from blastradius.rca import random_baseline, rules, statistical
from blastradius.rca.recording import FULL, View
from blastradius.rca.types import NO_FAULT, Candidate, Diagnosis

METHODS = {
    "rules": rules.diagnose,
    "statistical": statistical.diagnose,
    "random": random_baseline.diagnose,
}


@pytest.fixture(scope="module")
def scored(recordings: dict[str, Path]):
    ticks = itertools.count()
    return scoring.diagnose_runs(recordings.values(), METHODS, clock=lambda: next(ticks) * 0.5)


# statistics


def test_wilson_known_values() -> None:
    p = wilson(16, 20)
    assert (round(p.lo, 3), round(p.hi, 3)) == (0.584, 0.919)
    zero = wilson(0, 10)
    assert zero.lo == 0.0 and zero.hi == pytest.approx(0.2775, abs=1e-4)
    full = wilson(10, 10)
    assert full.hi == pytest.approx(1.0) and full.lo == pytest.approx(0.7225, abs=1e-4)
    assert wilson(0, 0).p is None
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_mcnemar_exact() -> None:
    assert mcnemar_exact([True] * 5, [False] * 5).p_value == pytest.approx(0.0625)
    m = mcnemar_exact([True] + [False] * 9, [False] + [True] * 9)
    assert (m.b, m.c) == (1, 9)
    assert m.p_value == pytest.approx(2 * 11 / 1024)
    assert mcnemar_exact([True, False] * 3, [False, True] * 3).p_value == 1.0
    assert mcnemar_exact([True, True], [True, True]).p_value == 1.0
    with pytest.raises(ValueError):
        mcnemar_exact([True], [True, False])


def test_holm() -> None:
    out = holm({"a": 0.01, "b": 0.04, "c": 0.03})
    assert out["a"]["p_holm"] == pytest.approx(0.03)
    assert out["c"]["p_holm"] == pytest.approx(0.06)
    assert out["b"]["p_holm"] == pytest.approx(0.06)  # monotone
    assert [out[k]["reject"] for k in "abc"] == [True, False, False]


def test_paired_bootstrap() -> None:
    same = paired_bootstrap_diff([True, False] * 10, [True, False] * 10, resamples=200)
    assert (same["diff"], same["lo"], same["hi"]) == (0.0, 0.0, 0.0)
    better = paired_bootstrap_diff([True] * 10, [False] * 10, resamples=200)
    assert (better["diff"], better["lo"], better["hi"]) == (1.0, 1.0, 1.0)
    mixed = paired_bootstrap_diff([True] * 6 + [False] * 4, [False] * 10, resamples=500, seed=3)
    assert mixed["lo"] <= 0.6 <= mixed["hi"]
    assert mixed == paired_bootstrap_diff(
        [True] * 6 + [False] * 4, [False] * 10, resamples=500, seed=3
    )


# per-run scoring


def _truth(fault_id: str, component: str, fault_type: str) -> scoring.Truth:
    return scoring.Truth("r_x", fault_id, component, fault_type, True)


def test_score_fault_and_control() -> None:
    d = Diagnosis(
        (
            Candidate("gateway", "error_responses"),
            Candidate("mock_llm", "added_latency"),
            Candidate("mock_llm", "error_responses"),
            NO_FAULT,
        )
    )
    s = scoring.score(d, _truth("F1", "mock_llm", "error_responses"))
    assert s == {
        "top1_component": False,
        "top3_component": True,
        "top1_pair": False,
        "top3_pair": True,
    }
    control = _truth("none", "none", "none")
    assert all(scoring.score(Diagnosis((NO_FAULT,)), control).values())
    # "none" is the 4th pair and the 3rd distinct component.
    assert scoring.score(d, control) == {
        "top1_component": False,
        "top3_component": True,
        "top1_pair": False,
        "top3_pair": False,
    }
    assert not any(scoring.score(None, control).values())


def test_random_baseline_ranks_all_five_components() -> None:
    view = View(FULL, 0.0, (), (), (), None, None)
    d = random_baseline.diagnose(view, 123.0)
    assert sorted(d.components()) == sorted(["gateway", "checker", "mock_llm", "redis", "none"])
    assert random_baseline.diagnose(view, 123.0) == d
    tops = {random_baseline.diagnose(view, float(t)).top.component for t in range(50)}
    assert len(tops) == 5


# end to end on synthetic recordings


def test_methods_get_only_view_and_incident_time(recordings: dict[str, Path]) -> None:
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return Diagnosis((NO_FAULT,))

    scoring.diagnose_runs([recordings["F1"]], {"spy": spy}, views=(FULL,))
    ((args, kwargs),) = calls
    assert kwargs == {} and isinstance(args[0], View) and isinstance(args[1], float)


def test_evaluate_on_synthetic_recordings(scored) -> None:
    records, truths = scored
    res = scoring.evaluate(records, truths, bootstrap_resamples=200)
    assert res["n_runs"] == {"fault": 6, "control": 1}
    rules_full = res["methods"]["rules"]["full"]
    assert rules_full["fault_runs"]["top1_component"]["k"] == 6
    assert rules_full["fault_runs"]["top1_pair"]["k"] == 6
    assert rules_full["controls"]["false_alarm"]["k"] == 0
    assert set(rules_full["per_fault"]) == {"F1", "F2", "F3", "F4", "F5", "F6"}
    assert all(v["top1_component"]["n"] == 1 for v in rules_full["per_fault"].values())
    # D-142: F4 app-only has the right component, the wrong type.
    stat_app = res["methods"]["statistical"]["app_only"]
    assert stat_app["fault_runs"]["top1_component"]["k"] == 6
    assert stat_app["fault_runs"]["top1_pair"]["k"] == 5
    assert stat_app["per_fault"]["F4"]["top1_pair"]["k"] == 0
    assert rules_full["compute_s"]["median"] == 0.5
    primary = res["primary"]
    assert primary["family"] == ["statistical"]  # random is descriptive only
    t = primary["tests"]["statistical"]
    assert (t["n"], t["b"], t["c"], t["p"], t["p_holm"], t["reject"]) == (6, 0, 0, 1.0, 1.0, False)
    md = scoring.to_markdown(res)
    assert "## Primary comparison" in md and "random guess" in md
    assert chr(0x2014) not in md and chr(0x2013) not in md


def test_failed_diagnoses_count_as_wrong(recordings: dict[str, Path]) -> None:
    def broken(view, incident):
        raise RuntimeError("no answer")

    records, truths = scoring.diagnose_runs(
        recordings.values(), {"rules": rules.diagnose, "broken": broken}, views=(FULL,)
    )
    assert all(r.error == "RuntimeError: no answer" for r in records if r.method == "broken")
    res = scoring.evaluate(records, truths, bootstrap_resamples=100)
    b = res["methods"]["broken"]["full"]
    assert b["failed"] == 7
    assert b["fault_runs"]["top1_component"]["k"] == 0
    assert b["controls"]["false_alarm"]["k"] == 1
    t = res["primary"]["tests"]["broken"]
    assert (t["b"], t["c"]) == (0, 6)
    assert t["p"] == pytest.approx(2 / 64)


def test_unverified_runs_are_excluded_and_counted(scored) -> None:
    records, truths = scored
    dropped = next(t for t in truths if t.fault_id == "F3")
    truths = [replace(t, verified=False) if t is dropped else t for t in truths]
    res = scoring.evaluate(records, truths, bootstrap_resamples=100)
    assert res["excluded_unverified"] == [dropped.run_id]
    assert res["n_runs"]["fault"] == 5
    assert "F3" not in res["methods"]["rules"]["full"]["per_fault"]


def test_family_method_must_cover_every_fault_run(scored) -> None:
    records, truths = scored
    one = next(t.run_id for t in truths if t.fault_id == "F2")
    partial = [
        r for r in records if not (r.method == "statistical" and r.run_id == one and r.view == FULL)
    ]
    with pytest.raises(ValueError, match="missing"):
        scoring.evaluate(partial, truths, bootstrap_resamples=100)
    res = scoring.evaluate(partial, truths, family=[], bootstrap_resamples=100)
    assert res["methods"]["statistical"]["full"]["missing_runs"] == [one]


def test_duplicate_diagnoses_are_rejected(scored) -> None:
    records, truths = scored
    with pytest.raises(ValueError, match="two diagnoses"):
        scoring.evaluate([*records, records[0]], truths)


def test_truth_carries_the_fault_window_from_issue() -> None:
    from blastradius.eval.scoring import truth_from_ground_truth

    gt = {
        "run_id": "r_1", "fault_id": "F2", "component": "redis", "fault_type": "unavailable",
        "injection_verified": True,
        "inject_issued_at": "2027-01-01T00:02:30.000000Z",
        "inject_confirmed_at": "2027-01-01T00:02:31.080000Z",
        "revert_issued_at": "2027-01-01T00:04:31.180000Z",
    }  # fmt: skip
    t = truth_from_ground_truth(gt)
    assert t.fault_window_start == 1798761750.0  # issue, not confirmation (D-160)
    assert t.fault_window_end == 1798761871.18
    assert t.inject_confirmed == pytest.approx(1798761751.08)
    assert truth_from_ground_truth({**gt, "inject_confirmed_at": None}).inject_confirmed is None
