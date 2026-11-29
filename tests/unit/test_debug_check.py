from __future__ import annotations

from blastradius.jaeger import Span
from blastradius.scripts import debug_check


def _span(**attrs) -> Span:
    return Span("gateway", "t", "s", "", "POST", "3", 0, 1, "0", attrs)


def test_windows() -> None:
    gt = {
        "inject_issued_at": "2027-01-01T00:02:30.000000Z",
        "inject_confirmed_at": "2027-01-01T00:02:30.500000Z",
        "revert_issued_at": "2027-01-01T00:04:30.500000Z",
        "revert_confirmed_at": "2027-01-01T00:04:31.000000Z",
    }
    ws = debug_check.windows(gt, 1798761960.0)
    inc = 1798761750.5
    assert ws["baseline"] == (inc - 120, inc)
    assert ws["fault"] == (inc + 10, inc + 120)
    assert ws["recovery"] == (inc + 120.5 + 30, 1798761960.0)


def test_callee_from_port_or_url() -> None:
    assert debug_check._callee(_span(**{"net.peer.port": 16379})) == "redis"
    assert debug_check._callee(_span(**{"server.port": 18002})) == "mock_llm"
    assert (
        debug_check._callee(_span(**{"url.full": "http://toxiproxy:18001/classify"})) == "checker"
    )
    assert debug_check._callee(_span(**{"url.full": "http://x:9999/"})) is None
