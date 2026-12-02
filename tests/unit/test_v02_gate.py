"""Gate before the v0.2 dev set (D-182). Mini recordings; no server."""

from __future__ import annotations

import json
from pathlib import Path

from test_v02_capacity import NAMES, make_run
from v02_mini import write_run

from blastradius.v02 import gate, visibility


def headroom_root(tmp: Path, **kw) -> Path:
    root = tmp / "headroom-30"
    for i, sid in enumerate(("G10", "G07", "G04", "C3")):
        make_run(root, f"h_{i}", NAMES[sid], **(kw if i == 0 else {}))
    lines = [{"run_id": f"h_{i}", "index": i} for i in range(4)]
    (root / "runs.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    return root


def debug_root(tmp: Path, kinds=("g15", "block_drop", "memory", "queue", "none")) -> Path:
    root = tmp / "debug"
    for k in kinds:
        write_run(root, f"d_{k}", k)
    (root / "runs.jsonl").write_text(
        "".join(json.dumps({"run_id": f"d_{k}", "index": i}) + "\n" for i, k in enumerate(kinds))
    )
    return root


def test_g15_share_is_reported_whether_visible_or_not(tmp_path) -> None:
    r = visibility.check_run(write_run(tmp_path, "r", "g15"))
    assert 0.6 < r["key_values"]["calls->checker.error_share"] < 0.8
    n = visibility.check_run(write_run(tmp_path, "n", "none"))
    assert n["key_values"]["calls->checker.error_share"] == 0.0


def test_gate_passes_when_every_condition_holds(tmp_path) -> None:
    out = gate.gate(debug_root(tmp_path), [headroom_root(tmp_path)])
    assert out["passed"], out["conditions"]
    assert out["load_rps"] == 30.0 and 0.5 <= out["g15_checker_call_failure_share"] <= 0.9


def test_gate_fails_on_each_condition(tmp_path) -> None:
    # 2: an invisible fault
    out = gate.gate(
        debug_root(tmp_path / "a", ("g15", "invisible")), [headroom_root(tmp_path / "a")]
    )
    assert not out["conditions"]["2_every_fault_visible"] and not out["passed"]
    # 3: no G15 run, so no share
    out = gate.gate(debug_root(tmp_path / "b", ("block_drop",)), [headroom_root(tmp_path / "b")])
    assert not out["conditions"]["3_g15_share_in_0.5_to_0.9"]
    # 1 and 4: a headroom run where the Coach service went inactive
    out = gate.gate(debug_root(tmp_path / "c"), [headroom_root(tmp_path / "c", coach="inactive")])
    assert not out["conditions"]["4_coach_unchanged"]
    assert not out["conditions"]["1_headroom_passed"]
    # 5: a qdisc left after a debug run
    root = debug_root(tmp_path / "d")
    m = json.loads((root / "d_memory" / "manifest.json").read_text())
    m["checks"]["post_run"]["clean"] = False
    (root / "d_memory" / "manifest.json").write_text(json.dumps(m))
    out = gate.gate(root, [headroom_root(tmp_path / "d")])
    assert not out["conditions"]["5_no_qdisc_left"]


def test_gate_later_debug_root_replaces_a_condition(tmp_path) -> None:
    """D-185: a rerun of G09 in a second debug root replaces the first run."""
    first = debug_root(tmp_path / "x", ("g15", "invisible", "none"))
    second = tmp_path / "debug2"
    write_run(second, "e_g15", "g15")
    (second / "runs.jsonl").write_text(json.dumps({"run_id": "e_g15", "index": 0}) + "\n")
    out = gate.gate([first, second], [headroom_root(tmp_path / "x")])
    assert out["not_visible"] == ["llm_partial_503_5pct"]  # still there: not rerun
    assert len(out["runs"]) == 4 + 3 + 1
