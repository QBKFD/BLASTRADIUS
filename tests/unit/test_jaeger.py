from __future__ import annotations

import httpx

from blastradius.jaeger import JaegerClient, rfc3339, spans_from_result


def _span(trace: str, span: str, name: str, attrs: list | None = None, parent: str = "") -> dict:
    return {
        "traceId": trace,
        "spanId": span,
        "parentSpanId": parent,
        "name": name,
        "kind": 2,
        "startTimeUnixNano": "1795876195951498893",
        "endTimeUnixNano": "1795876195961498893",
        "status": {"code": 2},
        "attributes": attrs or [],
        "flags": 1,
    }


def _resource(service: str, spans: list[dict]) -> dict:
    return {
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"scope": {"name": "x"}, "spans": spans}],
    }


PAYLOAD = {
    "result": {
        "resourceSpans": [
            _resource(
                "gateway",
                [
                    _span("t1", "a", "POST /v1/chat"),
                    _span(
                        "t1",
                        "b",
                        "INCRBY EXPIRE",
                        [
                            {"key": "db.system", "value": {"stringValue": "redis"}},
                            {"key": "net.peer.port", "value": {"intValue": "16379"}},
                        ],
                        parent="a",
                    ),
                ],
            ),
            _resource("checker", [_span("t1", "c", "POST /classify", parent="a")]),
        ]
    }
}


def test_spans_from_result_flattens_otlp_json() -> None:
    spans = spans_from_result(PAYLOAD)
    assert [(s.service, s.name) for s in spans] == [
        ("gateway", "POST /v1/chat"),
        ("gateway", "INCRBY EXPIRE"),
        ("checker", "POST /classify"),
    ]
    redis = spans[1]
    assert redis.attributes == {"db.system": "redis", "net.peer.port": 16379}
    assert redis.parent_span_id == "a"
    assert redis.end_ns - redis.start_ns == 10_000_000
    assert redis.status_code == "2"


def test_client_uses_v3_paths_and_params() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v3/services":
            return httpx.Response(200, json={"services": ["gateway", "checker"]})
        if request.url.path == "/api/v3/traces":
            return httpx.Response(200, json=PAYLOAD)
        if request.url.path == "/api/v3/traces/t1":
            return httpx.Response(200, json=PAYLOAD)
        return httpx.Response(404, json={"error": {"httpCode": 404}})

    jaeger = JaegerClient(httpx.Client(transport=httpx.MockTransport(handler)), "http://j")
    assert jaeger.services() == ["gateway", "checker"]
    assert len(jaeger.find_traces("gateway", 1_767_225_600.0, 1_767_225_660.0, limit=7)) == 3
    assert len(jaeger.get_trace("t1")) == 3
    params = dict(seen[1].url.params)
    assert params == {
        "query.service_name": "gateway",
        "query.start_time_min": "2026-01-01T00:00:00.000000Z",
        "query.start_time_max": "2026-01-01T00:01:00.000000Z",
        "query.num_traces": "7",
    }
    assert not any(r.url.path in ("/api/services", "/api/traces") for r in seen)


def test_no_traces_found_is_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"httpCode": 404, "message": "No traces found"}})

    jaeger = JaegerClient(httpx.Client(transport=httpx.MockTransport(handler)), "http://j")
    assert jaeger.find_traces("gateway", 0.0, 60.0) == []


def test_rfc3339() -> None:
    assert rfc3339(1_767_225_600.5) == "2026-01-01T00:00:00.500000Z"
