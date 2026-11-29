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
    inc = 1798761750.0  # issue time (D-120)
    assert ws["baseline"] == (inc - 120, inc)
    assert ws["fault"] == (inc + 10, inc + 120.5)
    assert ws["recovery"] == (inc + 121.0 + 30, 1798761960.0)


def test_callee_from_port_or_url() -> None:
    assert debug_check._callee(_span(**{"net.peer.port": 16379})) == "redis"
    assert debug_check._callee(_span(**{"server.port": 18002})) == "mock_llm"
    assert (
        debug_check._callee(_span(**{"url.full": "http://toxiproxy:18001/classify"})) == "checker"
    )
    assert debug_check._callee(_span(**{"url.full": "http://x:9999/"})) is None


def _client(shares: dict, p95: float = 700.0) -> dict:
    return {"status_share": shares, "latency_p95_ms": p95}


def _srv(rps: float, status: dict | None = None, p50: float = 5.0) -> dict:
    return {"rps": rps, "status": status or {"200": 1}, "p50_ms": p50, "p95_ms": p50 * 2}


def _window(checker_rps, llm_rps, gw_calls=None) -> dict:
    return {
        "server_spans": {
            "gateway": _srv(40),
            "checker": _srv(checker_rps),
            "mock_llm": _srv(llm_rps, p50=300),
        },
        "gateway_client_calls": gw_calls or {},
        "llm_attempts": {},
        "gateway_decision": {},
        "checker_verdict_spans": {},
    }


def _result(fault_id: str, fault_client: dict, fault_traces: dict, fault_docker: dict, up: dict):
    base = _client({"200": 0.95, "403": 0.05})
    running = {"checker": {"states": {"running": 10}, "cpu_mean": 5.0}}
    return {
        "fault_id": fault_id,
        "injection_verified": True,
        "client": {"baseline": base, "fault": fault_client, "recovery": base},
        "traces": {"baseline": _window(40, 38), "fault": fault_traces, "recovery": _window(40, 38)},
        "docker": {"baseline": running, "fault": fault_docker, "recovery": running},
        "metrics": {"fault": {"up": up}},
        "manifest_checks": {"post_run_healthy": True},
        "trace_completeness": {"ratio": 1.0, "below_threshold": False},
    }


def test_expectations_f5_pass_and_fail() -> None:
    from blastradius.scripts.expectations import checks

    good = _result(
        "F5",
        _client({"403": 1.0}),
        _window(0, 0, {"checker": {"spans": 100, "error_status": 100}}),
        {"checker": {"states": {"exited": 60}}},
        {"checker": {"samples": 24, "zero": 24}},
    )
    assert [c["check"] for c in checks(good) if not c["ok"]] == []
    bad = _result(
        "F5",
        _client({"200": 0.95, "403": 0.05}),
        _window(40, 38),
        {"checker": {"states": {"running": 60}}},
        {"checker": {"samples": 24, "zero": 0}},
    )
    failed = [c["check"] for c in checks(bad) if not c["ok"]]
    assert "client 403 share >= 0.95" in failed
    assert "checker container not running in docker_stats" in failed
