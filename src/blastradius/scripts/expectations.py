"""FAULTS.md expected symptoms as checks on a debug_check result. Thresholds are
loose on purpose: they test that a fault does what FAULTS.md says, not how
strongly. Written before the debug runs (except F1, whose first run failed in
export before any symptom was read)."""

from __future__ import annotations


def _share(view: dict, status: str) -> float:
    return view["status_share"].get(status, 0.0)


def _five_xx(view: dict) -> float:
    return sum(v for k, v in view["status_share"].items() if k.isdigit() and int(k) >= 500)


def _srv(res: dict, window: str, svc: str) -> dict:
    return res["traces"][window]["server_spans"][svc]


def _ratio(a, b):
    return None if not b else a / b


def checks(res: dict) -> list[dict]:
    fid = res["fault_id"]
    cb, cf, cr = (res["client"][w] for w in ("baseline", "fault", "recovery"))
    out: list[dict] = []

    def add(name: str, observed, ok: bool) -> None:
        out.append({"check": name, "observed": observed, "ok": bool(ok)})

    def rps(window: str, svc: str) -> float:
        return _srv(res, window, svc)["rps"]

    def rate_ratio(svc: str):
        return _ratio(rps("fault", svc), rps("baseline", svc))

    add("injection verified", res["injection_verified"], res["injection_verified"])
    add("baseline 5xx share < 1%", round(_five_xx(cb), 4), _five_xx(cb) < 0.01)

    if fid == "F1":
        add("client 502 share >= 0.90", _share(cf, "502"), _share(cf, "502") >= 0.90)
        add("client 403 share 0.02..0.08", _share(cf, "403"), 0.02 <= _share(cf, "403") <= 0.08)
        st = _srv(res, "fault", "mock_llm")["status"]
        n = sum(st.values()) or 1
        add("mock_llm server 503 share >= 0.99", round(st.get("503", 0) / n, 4),
            st.get("503", 0) / n >= 0.99)  # fmt: skip
        r = rate_ratio("mock_llm")
        add("mock_llm rate unchanged (0.8..1.2, no retry on 503)", r, r and 0.8 <= r <= 1.2)
        r = rate_ratio("checker")
        add("checker rate unchanged (0.8..1.2)", r, r and 0.8 <= r <= 1.2)
        lat = (
            _srv(res, "fault", "mock_llm")["p50_ms"],
            _srv(res, "baseline", "mock_llm")["p50_ms"],
        )
        add("mock_llm p50 latency drops", lat, lat[0] is not None and lat[0] < lat[1])
    elif fid == "F2":
        add("client 503 share >= 0.95", _share(cf, "503"), _share(cf, "503") >= 0.95)
        r = rate_ratio("checker")
        add("checker rate about 0 (< 0.05 of baseline)", r, r is not None and r < 0.05)
        r = rate_ratio("mock_llm")
        add("mock_llm rate about 0 (< 0.05 of baseline)", r, r is not None and r < 0.05)
        redis = res["docker"]["fault"].get("redis", {}).get("states", {})
        add("redis container not running in docker_stats", redis, "running" not in redis)
        calls = res["traces"]["fault"]["gateway_client_calls"].get("redis", {})
        add("gateway redis client spans with error", calls, calls.get("error_status", 0) > 0)
    elif fid == "F3":
        st = _srv(res, "fault", "mock_llm")["status"]
        add("mock_llm returns 429", st, st.get("429", 0) > 0)
        r = rate_ratio("mock_llm")
        add("mock_llm request rate up (retries, > 1.0)", r, r is not None and r > 1.0)
        att = res["traces"]["fault"]["llm_attempts"]
        add("llm.call with more than one attempt", att, any(int(k) > 1 for k in att))
        s502 = _share(cf, "502")
        add("client 502 partial (0 < share < 0.95)", s502, 0 < s502 < 0.95)
        add("client p95 latency up", (cf["latency_p95_ms"], cb["latency_p95_ms"]),
            cf["latency_p95_ms"] > cb["latency_p95_ms"])  # fmt: skip
        r = rate_ratio("checker")
        add("checker rate unchanged (0.8..1.2)", r, r and 0.8 <= r <= 1.2)
    elif fid == "F4":
        lat = (_srv(res, "fault", "checker")["p50_ms"], _srv(res, "baseline", "checker")["p50_ms"])
        add("checker p50 latency at least 2x baseline", lat, lat[0] and lat[0] >= 2 * lat[1])
        add("client 5xx share < 5%", round(_five_xx(cf), 4), _five_xx(cf) < 0.05)
        cpu = res["docker"]["fault"].get("checker", {}).get("cpu_mean")
        add("checker docker cpu mean >= 80% of one core", cpu, cpu is not None and cpu >= 80)
        r = rate_ratio("mock_llm")
        add("mock_llm rate about unchanged (>= 0.8)", r, r is not None and r >= 0.8)
    elif fid == "F5":
        add("client 403 share >= 0.95", _share(cf, "403"), _share(cf, "403") >= 0.95)
        add("client 5xx share < 1%", round(_five_xx(cf), 4), _five_xx(cf) < 0.01)
        r = rate_ratio("checker")
        add("no checker server spans (< 0.01 of baseline)", r, r is not None and r < 0.01)
        r = rate_ratio("mock_llm")
        add("mock_llm rate about 0 (< 0.05 of baseline)", r, r is not None and r < 0.05)
        st = res["docker"]["fault"].get("checker", {}).get("states", {})
        add("checker container not running in docker_stats", st, "running" not in st)
        up = res["metrics"]["fault"]["up"].get("checker", {})
        add("prometheus up{job=checker} has zeros", up, up.get("zero", 0) > 0)
        calls = res["traces"]["fault"]["gateway_client_calls"].get("checker", {})
        add("gateway checker client spans with error", calls, calls.get("error_status", 0) > 0)
    elif fid == "F6":
        add("client 403 share >= 0.95", _share(cf, "403"), _share(cf, "403") >= 0.95)
        add("client 5xx share < 1%", round(_five_xx(cf), 4), _five_xx(cf) < 0.01)
        r = rate_ratio("checker")
        add("checker rate unchanged (0.8..1.2)", r, r and 0.8 <= r <= 1.2)
        v = res["traces"]["fault"]["checker_verdict_spans"]
        n = sum(v.values()) or 1
        add("checker verdict block >= 0.99", round(v.get("block", 0) / n, 4),
            v.get("block", 0) / n >= 0.99)  # fmt: skip
        r = rate_ratio("mock_llm")
        add("mock_llm rate about 0 (< 0.05 of baseline)", r, r is not None and r < 0.05)
    elif fid == "none":
        add("fault window 5xx share < 1%", round(_five_xx(cf), 4), _five_xx(cf) < 0.01)
        add("fault window 403 share 0.02..0.08", _share(cf, "403"),
            0.02 <= _share(cf, "403") <= 0.08)  # fmt: skip

    d200 = abs(_share(cr, "200") - _share(cb, "200"))
    add("recovery 200 share within 0.03 of baseline", round(d200, 4), d200 <= 0.03)
    states = {c: v["states"] for c, v in res["docker"]["recovery"].items()}
    add("recovery: every container running", states,
        all(set(s) == {"running"} for s in states.values()))  # fmt: skip
    mc = res.get("manifest_checks") or {}
    add("post-run healthy (manifest)", mc.get("post_run_healthy"), mc.get("post_run_healthy"))
    tc = res.get("trace_completeness") or {}
    add("trace completeness >= 0.99", tc.get("ratio"), not tc.get("below_threshold", True))
    return out
