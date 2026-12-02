"""The README results block and the charts come from results/test/results.json."""

from pathlib import Path

import pytest

from blastradius.scripts import figures

ROOT = Path(__file__).resolve().parents[2]


def test_readme_block_matches_results():
    d = figures.load(ROOT / figures.RESULTS)
    text = (ROOT / figures.README).read_text()
    assert figures.replace_block(text, figures.readme_block(d)) == text


def test_block_numbers_come_from_results():
    d = figures.load(ROOT / figures.RESULTS)
    block = figures.readme_block(d)
    fa = d["main"]["methods"]["rules"]["full"]["controls"]["false_alarm"]
    assert f"{fa['k']}/{fa['n']}" in block
    assert block.startswith(figures.BEGIN) and block.endswith(figures.END)


def test_charts_written(tmp_path):
    pytest.importorskip("matplotlib")
    import matplotlib

    matplotlib.use("Agg")
    d = figures.load(ROOT / figures.RESULTS)
    for f in (figures.fig_accuracy, figures.fig_false_alarms, figures.fig_window):
        path = f(d, tmp_path)
        assert path.stat().st_size > 10_000
