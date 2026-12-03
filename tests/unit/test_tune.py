"""D-167 tuning mechanics on synthetic recordings (no dev data)."""

from __future__ import annotations

from blastradius.eval.scoring import Truth
from blastradius.scripts import tune


def test_grid_sizes_match_d167() -> None:
    assert len(tune.settings("rules")) == 324
    assert len(tune.settings("statistical")) == 135


def test_defaults_are_in_each_grid() -> None:
    for method in tune.GRIDS:
        assert any(tune.off_default(method, s) == 0 for s in tune.settings(method))


def _t(fid: str) -> Truth:
    comp = {"none": "none", "F1": "mock_llm"}[fid]
    return Truth(f"r_{fid}", fid, comp, "none" if fid == "none" else "error_responses", True)


def _row(correct: bool, top1: str) -> dict:
    return {"top1_component": correct, "top3_component": correct, "top1_pair": correct,
            "top3_pair": correct, "error": False, "top1": top1}  # fmt: skip


def test_selection_order(monkeypatch) -> None:
    monkeypatch.setattr(
        tune, "settings", lambda m, t=None: [{"a": 1}, {"a": 2}, {"a": 3}, {"a": 4}]
    )
    monkeypatch.setattr(tune, "off_default", lambda m, s, t=None: {1: 1, 2: 1, 3: 0, 4: 0}[s["a"]])
    truths = [_t("F1"), _t("F1"), _t("none")]
    rows = [
        [
            _row(True, "mock_llm"),
            _row(False, "redis"),
            _row(True, "none"),
        ],  # acc 1, 0 alarms, off 1
        [_row(True, "mock_llm"), _row(True, "mock_llm"), _row(False, "gateway")],  # acc 2, 1 alarm
        [_row(True, "mock_llm"), _row(True, "mock_llm"), _row(True, "none")],  # acc 2, 0, off 0
        [_row(True, "mock_llm"), _row(True, "mock_llm"), _row(True, "none")],  # same, later
    ]
    assert tune.select("rules", rows, truths, [0, 1, 2]) == 2
    # leaving out run 1 makes settings 0, 2, 3 tie on accuracy and alarms; 2 is simpler
    assert tune.select("rules", rows, truths, [0, 2]) == 2


def test_search_on_synthetic_recordings(tmp_path, monkeypatch) -> None:
    from blastradius.rca.synthetic import SynthConfig, generate

    dirs = [generate(SynthConfig(fault_id=f, seed=i), tmp_path) for i, f in
            enumerate(["F1", "F5", "none"])]  # fmt: skip
    small = {"rules": [("share_rise", (0.3,))],
             "statistical": [("z_threshold", (3.0, 4.0))]}  # fmt: skip
    monkeypatch.setattr(tune, "GRIDS", small)
    scored = [tune.score_run(d) for d in dirs]
    assert all(len(r["rows"][("statistical", "full")]) == 2 for r in scored)
    res = tune.search("statistical", "full", scored)
    assert res["settings_searched"] == 2
    assert res["chosen"]["z_threshold"] in (3.0, 4.0)
    assert set(res["chosen_scores"]) >= {"top1_component", "per_fault", "false_alarms"}
    assert res["leave_one_run_out"]["controls"] == 1
    assert res["default_in_grid"] is True  # z_threshold 3.0 is the default


def test_v02_grid_and_base_params() -> None:
    """D-182: the v0.2 rules grid adds block_shift and queue_rise to D-167's and is
    applied to the v0.2 defaults; v0.1 keeps the D-167 grid and RuleParams()."""
    from blastradius.rca import rules

    assert len(tune.settings("rules")) == 324
    assert len(tune.settings("rules", "v0.2")) == 324 * 9
    assert len(tune.settings("statistical", "v0.2")) == len(tune.settings("statistical"))
    assert tune.base_params("rules") == rules.RuleParams()
    assert tune.base_params("rules", "v0.2").independent_output_rules
    default = {"share_rise": 0.3, "served_ratio_max": 0.2, "throttle_rise": 0.1,
               "latency_ratio": 2.0, "cpu_ratio": 2.0, "block_shift": 0.02,
               "queue_rise": 20.0}  # fmt: skip
    assert tune.off_default("rules", default, "v0.2") == 0
    assert default in tune.settings("rules", "v0.2")
