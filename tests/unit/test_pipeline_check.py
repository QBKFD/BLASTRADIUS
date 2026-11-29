from __future__ import annotations

import json
import sys
from pathlib import Path

from blastradius.rca.synthetic import SynthConfig, generate
from blastradius.scripts import pipeline_check


def test_pipeline_check_runs_on_synthetic_recordings(tmp_path: Path, monkeypatch, capsys) -> None:
    runs = [generate(SynthConfig(fault_id=f, seed=i), tmp_path / "rec") for i, f in
            enumerate(["F5", "none"])]  # fmt: skip
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["x", *map(str, runs), "--out", str(out)])
    pipeline_check.main()
    summary = json.loads(capsys.readouterr().out)
    assert summary["runs"] == 2
    assert summary["view_load_failures"] == []
    for cut in ("15", "30", "60", "120"):
        m = summary["methods"][cut]
        assert m["diagnoses"] == 2 * 2 * 3 and m["produced"] == m["diagnoses"]
        assert m["errors"] == 0
    assert summary["scorer"]["ran"] is True
    assert (out / "scores.json").exists()
