"""Fault visibility check (D-178) and the evidence the methods get: block rate
and queue depth. Mini v0.2 recordings written here; no server."""

from __future__ import annotations

import json
from pathlib import Path

from v02_mini import write_run

from blastradius.rca import llm_method
from blastradius.rca.features import Evidence
from blastradius.rca.recording import FULL, Series, View, load_incident_time, load_view
from blastradius.rca.topology import V02
from blastradius.v02 import visibility as vis


def test_judge_rules() -> None:
    assert vis.judge("errors", [0.0] * 5, [0.1] * 5)["visible"]
    assert not vis.judge("errors", [0.0] * 5, [0.01] * 5)["visible"]  # under the floor
    assert not vis.judge("cpu", [10, 30, 10, 30, 10], [25] * 5)["visible"]  # within 3 SE
    assert vis.judge("presence", [1.0] * 5, [None] * 5)["why"] == "disappears"
    assert vis.judge("queue_depth", [None] * 5, [9.0] * 5)["why"] == "appears"
    assert vis.judge("latency", [0.100] * 5, [0.104] * 5)["visible"] is False
    assert vis.judge("latency", [0.100] * 5, [0.110] * 5)["visible"] is True


def test_visible_faults_and_the_invisible_one_is_reported(tmp_path: Path) -> None:
    kinds = ("none", "block_drop", "memory", "queue", "invisible")
    runs = {f: write_run(tmp_path, f"r_{f}", f, seed=k) for k, f in enumerate(kinds)}
    results = {f: vis.check_run(r) for f, r in runs.items()}
    assert "checker.block_share" in results["block_drop"]["visible_signals"]
    assert "block_rate" in results["block_drop"]["visible_kinds"]
    assert results["memory"]["visible_kinds"] == ["anon_memory"]
    assert "worker.queue_pending" in results["queue"]["visible_signals"]
    assert not results["invisible"]["any_visible"]
    assert not results["none"]["any_visible"]  # no false signal on a plain control
    rep = vis.report(list(results.values()))
    assert rep["not_visible"] == ["llm_partial_503_5pct"]
    assert rep["controls"] == {"control_plain": []}


def test_check_roots_reads_runs_jsonl(tmp_path: Path) -> None:
    write_run(tmp_path, "r_a", "block_drop")
    (tmp_path / "runs.jsonl").write_text(
        json.dumps({"reset_failed": "r_x"})
        + "\n"
        + json.dumps({"run_id": "r_a", "index": 0})
        + "\n"
    )
    rep = vis.check_roots([tmp_path])
    assert rep["by_fault"] == {"retriever_empty_index": ["block_rate", "client"]}


# --- evidence the methods get ---------------------------------------------


def test_queue_gauge_is_a_feature_and_v01_gauges_are_not(tmp_path: Path) -> None:
    run = write_run(tmp_path, "r_q", "queue")
    ev = Evidence(load_view(run, FULL, topology=V02))
    inc = load_incident_time(run)
    before = ev.features("worker", inc - 100, inc - 5)
    during = ev.features("worker", inc, inc + 115)
    assert "m_gauge:worker_queue_pending" in during
    assert during["m_gauge:worker_queue_pending"] > before["m_gauge:worker_queue_pending"] + 5
    view = View("full", 10.0, (), (Series("http_server_in_flight_requests", {"job": "gateway"},
                                          ((1.0, 3.0),)),), (), None, None)  # fmt: skip
    assert not any(k.startswith("m_gauge:") for k in Evidence(view).features("gateway", 0, 5))


def test_block_rate_is_in_the_evidence_and_the_llm_summary(tmp_path: Path) -> None:
    run = write_run(tmp_path, "r_b", "block_drop")
    view = load_view(run, FULL, topology=V02)
    inc = load_incident_time(run)
    ev = Evidence(view)
    feats = ev.features("checker", inc - 100, inc - 5)
    assert feats["attr:checker.verdict=block"] > 0.03
    assert "attr:gateway.decision=blocked" in ev.features("gateway", inc - 100, inc - 5)
    for variant in llm_method.VARIANTS:
        text = llm_method.build_summary(view, inc, variant=variant).text
        assert "attr:checker.verdict=block" in text, variant
        assert "attr:gateway.decision=blocked" in text, variant
        assert "m_gauge:worker_queue_pending" in text, variant
