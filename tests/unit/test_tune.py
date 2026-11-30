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
    monkeypatch.setattr(tune, "settings", lambda m: [{"a": 1}, {"a": 2}, {"a": 3}, {"a": 4}])
    monkeypatch.setattr(tune, "off_default", lambda m, s: {1: 1, 2: 1, 3: 0, 4: 0}[s["a"]])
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
    import multiprocessing as mp

    from blastradius.rca.synthetic import SynthConfig, generate

    dirs = [generate(SynthConfig(fault_id=f, seed=i), tmp_path) for i, f in
            enumerate(["F1", "F5", "none"])]  # fmt: skip
    runs, excluded = tune.load_runs(dirs)
    assert excluded == [] and len(runs) == 3
    tune._DATA["runs"] = runs
    small = {"statistical": [("z_threshold", (3.0, 4.0)), ("bin_s", (10.0,)),
                             ("share_sd_floor", (0.02,)), ("rel_sd_floor", (0.05,))]}  # fmt: skip
    monkeypatch.setattr(tune, "GRIDS", small)
    with mp.get_context("fork").Pool(2) as pool:
        res = tune.search("statistical", "full", pool)
    assert res["settings_searched"] == 2
    assert res["chosen"]["z_threshold"] in (3.0, 4.0)
    assert set(res["chosen_scores"]) >= {"top1_component", "per_fault", "false_alarms"}
    assert res["leave_one_run_out"]["controls"] == 1
