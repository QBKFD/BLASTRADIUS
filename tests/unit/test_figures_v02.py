"""The v0.2 README results block and charts come from results/v02-test/results.json."""

from pathlib import Path

import pytest

from blastradius.scripts import figures_v02 as fig

ROOT = Path(__file__).resolve().parents[2]


def test_readme_v02_block_matches_results():
    d = fig.load(ROOT / fig.RESULTS)
    text = (ROOT / fig.README).read_text()
    assert fig.replace_block(text, fig.readme_block(d), fig.BEGIN, fig.END) == text
    assert fig.main(["--check", "--results", str(ROOT / fig.RESULTS),
                     "--readme", str(ROOT / fig.README)]) == 0  # fmt: skip


def test_v02_block_numbers_come_from_results():
    d = fig.load(ROOT / fig.RESULTS)
    block = fig.readme_block(d)
    assert block.startswith(fig.BEGIN) and block.endswith(fig.END)
    m = d["main"]["methods"]
    opus = m["llm_opus"]["full"]
    fa = opus["controls"]["false_alarm"]
    t1 = opus["fault_runs"]["top1_component"]
    assert f"{fa['k']}/{fa['n']}" in block and f"{t1['k']}/{t1['n']}" in block
    t = d["primary"]["tests"]["top1_component:llm_opus"]
    assert f"{t['p_holm']:.4f}" in block
    assert f"Holm over {d['primary']['holm_tests']} tests" in block


def test_v01_and_v02_blocks_both_in_readme():
    from blastradius.scripts import figures

    text = (ROOT / fig.README).read_text()
    assert text.index(fig.BEGIN) < text.index(figures.BEGIN)  # v0.2 leads


def test_v02_charts_written(tmp_path):
    pytest.importorskip("matplotlib")
    import matplotlib

    matplotlib.use("Agg")
    d = fig.load(ROOT / fig.RESULTS)
    for f in fig.CHARTS:
        assert f(d, tmp_path).stat().st_size > 10_000
