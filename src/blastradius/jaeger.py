"""Jaeger v2 query client for the api_v3 HTTP endpoints.

Jaeger 2.23 no longer serves the v1 paths (/api/services, /api/traces). The v3
paths, checked against the running server on 2026-11-28:

  GET /api/v3/services                 -> {"services": [...]}
  GET /api/v3/traces?query.service_name=S&query.start_time_min=T0
      &query.start_time_max=T1&query.num_traces=N
                                       -> {"result": {"resourceSpans": [...]}}
  GET /api/v3/traces/{trace_id}        -> same shape, one trace

Start and end times are RFC 3339 and both are required. Spans come back as OTLP
JSON, grouped by resource.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

DEFAULT_URL = "http://127.0.0.1:16686"


def rfc3339(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class Span:
    service: str
    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    kind: str
    start_ns: int
    end_ns: int
    status_code: str
    attributes: dict


def _value(v: dict):
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        return int(v["intValue"])
    return v


def _attrs(items: list[dict] | None) -> dict:
    return {a["key"]: _value(a.get("value", {})) for a in items or []}


def spans_from_result(payload: dict) -> list[Span]:
    """Flatten an api_v3 traces response to spans."""
    out: list[Span] = []
    for rs in payload.get("result", {}).get("resourceSpans", []):
        service = str(_attrs(rs.get("resource", {}).get("attributes")).get("service.name", ""))
        for ss in rs.get("scopeSpans", []):
            for sp in ss.get("spans", []):
                out.append(
                    Span(
                        service=service,
                        trace_id=sp["traceId"],
                        span_id=sp["spanId"],
                        parent_span_id=sp.get("parentSpanId", ""),
                        name=sp["name"],
                        kind=str(sp.get("kind", "")),
                        start_ns=int(sp["startTimeUnixNano"]),
                        end_ns=int(sp["endTimeUnixNano"]),
                        status_code=str(sp.get("status", {}).get("code", "")),
                        attributes=_attrs(sp.get("attributes")),
                    )
                )
    return out


class JaegerClient:
    def __init__(self, client: httpx.Client, base_url: str = DEFAULT_URL) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")

    def services(self) -> list[str]:
        resp = self.client.get(self.base_url + "/api/v3/services")
        resp.raise_for_status()
        return list(resp.json().get("services", []))

    def find_traces_raw(self, service: str, start: float, end: float, limit: int = 100) -> dict:
        """The api_v3 response as returned; an empty result if no traces matched."""
        params = {
            "query.service_name": service,
            "query.start_time_min": rfc3339(start),
            "query.start_time_max": rfc3339(end),
            "query.num_traces": str(limit),
        }
        resp = self.client.get(self.base_url + "/api/v3/traces", params=params)
        if resp.status_code == 404:  # no traces in the window
            return {"result": {"resourceSpans": []}}
        resp.raise_for_status()
        return resp.json()

    def find_traces(self, service: str, start: float, end: float, limit: int = 100) -> list[Span]:
        return spans_from_result(self.find_traces_raw(service, start, end, limit))

    def get_trace(self, trace_id: str) -> list[Span]:
        resp = self.client.get(self.base_url + f"/api/v3/traces/{trace_id}")
        resp.raise_for_status()
        return spans_from_result(resp.json())

    def get_trace_raw(self, trace_id: str) -> dict:
        """One trace as the api_v3 response, unchanged."""
        resp = self.client.get(self.base_url + f"/api/v3/traces/{trace_id}")
        resp.raise_for_status()
        return resp.json()


def trace_ids(payload: dict) -> set[str]:
    """Distinct trace IDs in an api_v3 traces response."""
    return {
        sp["traceId"]
        for rs in payload.get("result", {}).get("resourceSpans", [])
        for ss in rs.get("scopeSpans", [])
        for sp in ss.get("spans", [])
    }
