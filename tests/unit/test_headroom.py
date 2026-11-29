from __future__ import annotations

import pytest

from blastradius.scripts import headroom


def _rows(points):
    return [
        {"ts": t, "nr_periods": p, "nr_throttled": n, "throttled_usec": u, "oom_kill": k}
        for t, p, n, u, k in points
    ]


def test_throttle_share_over_window() -> None:
    rows = _rows([(0, 0, 0, 0, 0), (10, 100, 0, 0, 0), (130, 1300, 240, 12_000_000, 0)])
    out = headroom.throttle_share(rows, 10.5, 130.5)
    assert out["share"] == pytest.approx(12 / 120)
    assert out["throttled_periods_share"] == pytest.approx(240 / 1200)


def test_oom_increase_and_reset() -> None:
    cg = {
        "a": _rows([(0, 0, 0, 0, 0), (1, 0, 0, 0, 1), (2, 0, 0, 0, 1)]),
        "b": _rows([(0, 0, 0, 0, 3), (1, 0, 0, 0, 0)]),  # restarted: new cgroup
        "c": _rows([(0, 0, 0, 0, 0), (1, 0, 0, 0, 0)]),
    }
    assert headroom.oom_increases(cg) == {"a": 1}
