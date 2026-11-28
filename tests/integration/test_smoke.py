"""Smoke test from PLAN.md, stage 1. Needs the compose stack on the server:
  uv run pytest -m integration
Not run on the Mac."""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import httpx
import pytest

from blastradius.jaeger import JaegerClient
from blastradius.loadgen import prompts as prompt_set

pytestmark = pytest.mark.integration

GATEWAY = "http://127.0.0.1:18080/v1/chat"
JAEGER = "http://127.0.0.1:16686"
PROMETHEUS = "http://127.0.0.1:9090"


def _requests_total(client: httpx.Client) -> float:
    resp = client.get(
        PROMETHEUS + "/api/v1/query", params={"query": "sum(http_server_requests_total)"}
    )
    result = resp.json()["data"]["result"]
    return float(result[0]["value"][1]) if result else 0.0


def test_smoke() -> None:
    prompts = prompt_set.load(Path("data/prompts.jsonl"))
    benign = [p for p in prompts if p.label == "benign"][:20]
    malicious = [p for p in prompts if p.label == "malicious"][:3]
    with httpx.Client(timeout=15) as client:
        before = _requests_total(client)
        statuses = {}
        ids = []
        for p in benign + malicious:
            rid = uuid.uuid4().hex[:16]
            ids.append(rid)
            resp = client.post(
                GATEWAY,
                json={"client_id": "smoke", "prompt": p.text},
                headers={"X-Request-Id": rid},
            )
            statuses[p.prompt_id] = (p.label, resp.status_code)
        assert all(s == 200 for label, s in statuses.values() if label == "benign")
        assert all(s == 403 for label, s in statuses.values() if label == "malicious")

        targets = client.get(PROMETHEUS + "/api/v1/targets").json()["data"]["activeTargets"]
        assert {t["labels"]["job"] for t in targets} == {"gateway", "checker", "mock_llm"}
        assert all(t["health"] == "up" for t in targets)

        time.sleep(12)  # span batch delay plus two scrape intervals
        assert _requests_total(client) > before

        jaeger = JaegerClient(client, JAEGER)
        assert {"gateway", "checker", "mock_llm"} <= set(jaeger.services())
        now = time.time()
        gateway_spans = jaeger.find_traces("gateway", now - 300, now + 5, limit=50)
        trace_ids = {s.trace_id for s in gateway_spans}
        traces = [jaeger.get_trace(tid) for tid in sorted(trace_ids)[:20]]

    found = False
    for spans in traces:
        services = {s.service for s in spans}
        names = {s.name for s in spans}
        has_redis = any(s.attributes.get("db.system") == "redis" for s in spans)
        if {"gateway", "checker", "mock_llm"} <= services and "llm.call" in names and has_redis:
            found = True
            break
    assert found, "no trace with gateway, redis, checker and mock_llm spans"
