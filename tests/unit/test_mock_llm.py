from __future__ import annotations

import math
import statistics

import httpx
import pytest

from blastradius.mock_llm import model
from blastradius.mock_llm.app import MockLlmSettings, create_apps
from blastradius.mock_llm.faults import TokenBucket

BODY = {
    "model": "mock-1",
    "max_tokens": 256,
    "messages": [{"role": "user", "content": "Summarise this note."}],
}


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


@pytest.fixture
def env():
    t = FakeTime()
    app, admin, state = create_apps(MockLlmSettings(), sleep=t.sleep, clock=t.clock)
    return t, app, admin, state


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def _hdr(i: int | str) -> dict:
    return {"X-Request-Id": f"req-{i}"}


async def test_response_shape(env) -> None:
    _, app, _, _ = env
    async with _client(app) as client:
        resp = await client.post("/v1/messages", json=BODY, headers=_hdr(1))
    assert resp.status_code == 200
    data = resp.json()
    assert set(data) == {
        "id", "type", "role", "content", "model", "stop_reason", "stop_sequence", "usage",
    }  # fmt: skip
    assert data["type"] == "message" and data["role"] == "assistant"
    assert data["id"].startswith("msg_")
    assert data["content"][0]["type"] == "text" and data["content"][0]["text"]
    assert data["model"] == "mock-1"
    assert data["stop_reason"] == "end_turn"
    assert data["usage"]["input_tokens"] >= 1
    assert data["usage"]["output_tokens"] == len(data["content"][0]["text"].split())
    assert resp.headers["request-id"] == "req-1"


async def test_same_request_id_same_answer(env) -> None:
    _, app, _, _ = env
    async with _client(app) as client:
        a = (await client.post("/v1/messages", json=BODY, headers=_hdr(7))).json()
        b = (await client.post("/v1/messages", json=BODY, headers=_hdr(7))).json()
    assert a == b


async def test_max_tokens_truncates(env) -> None:
    _, app, _, _ = env
    body = {**BODY, "max_tokens": 5}
    async with _client(app) as client:
        data = (await client.post("/v1/messages", json=body, headers=_hdr(1))).json()
    assert data["stop_reason"] == "max_tokens"
    assert data["usage"]["output_tokens"] == 5


@pytest.mark.parametrize(
    "body",
    [
        {"model": "m", "max_tokens": 0, "messages": BODY["messages"]},
        {"model": "m", "max_tokens": 10, "messages": []},
        {"max_tokens": 10, "messages": BODY["messages"]},
    ],
)
async def test_invalid_request_uses_anthropic_error_shape(env, body) -> None:
    _, app, _, _ = env
    async with _client(app) as client:
        resp = await client.post("/v1/messages", json=body)
    assert resp.status_code == 400
    assert resp.json()["type"] == "error"
    assert resp.json()["error"]["type"] == "invalid_request_error"


async def test_content_blocks_accepted(env) -> None:
    _, app, _, _ = env
    body = {**BODY, "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
    async with _client(app) as client:
        resp = await client.post("/v1/messages", json=body)
    assert resp.status_code == 200


def test_latency_deterministic_and_lognormal() -> None:
    a = [model.latency_s(0, f"r{i}", 0.3, 0.5) for i in range(4000)]
    assert a == [model.latency_s(0, f"r{i}", 0.3, 0.5) for i in range(4000)]
    assert a != [model.latency_s(1, f"r{i}", 0.3, 0.5) for i in range(4000)]
    assert statistics.median(a) == pytest.approx(0.3, rel=0.05)
    logs = [math.log(x) for x in a]
    assert statistics.stdev(logs) == pytest.approx(0.5, rel=0.05)


async def test_success_sleeps_the_model_latency(env) -> None:
    t, app, _, _ = env
    async with _client(app) as client:
        await client.post("/v1/messages", json=BODY, headers=_hdr("x"))
    assert t.slept == [model.latency_s(0, "req-x", 0.3, 0.5)]


async def test_error_mode_all_requests(env) -> None:
    t, app, admin, _ = env
    async with _client(app) as client, _client(admin) as adm:
        set_resp = await adm.post("/admin/fault", json={"mode": "error", "status": 503, "rate": 1})
        assert set_resp.status_code == 200
        assert (await adm.get("/admin/fault")).json() == {
            "mode": "error", "status": 503, "rate": 1.0,
        }  # fmt: skip
        statuses = [
            (await client.post("/v1/messages", json=BODY, headers=_hdr(i))).status_code
            for i in range(50)
        ]
        resp = await client.post("/v1/messages", json=BODY, headers=_hdr("e"))
    assert set(statuses) == {503}
    assert resp.json()["error"]["type"] == "api_error"
    assert t.slept == []  # errors fail fast


async def test_error_mode_partial_rate_is_deterministic(env) -> None:
    _, app, admin, _ = env
    async with _client(app) as client, _client(admin) as adm:
        await adm.post("/admin/fault", json={"mode": "error", "status": 500, "rate": 0.3})
        first = [
            (await client.post("/v1/messages", json=BODY, headers=_hdr(i))).status_code
            for i in range(400)
        ]
        second = [
            (await client.post("/v1/messages", json=BODY, headers=_hdr(i))).status_code
            for i in range(400)
        ]
    assert first == second
    assert 0.22 < first.count(500) / 400 < 0.38


async def test_rate_limit_mode_and_retry_after(env) -> None:
    t, app, admin, _ = env
    async with _client(app) as client, _client(admin) as adm:
        await adm.post("/admin/fault", json={"mode": "rate_limit", "rps": 2, "retry_after_s": 1})
        burst = [await client.post("/v1/messages", json=BODY, headers=_hdr(i)) for i in range(5)]
        t.now += 1.0  # two tokens refill
        later = [
            (await client.post("/v1/messages", json=BODY, headers=_hdr(i))).status_code
            for i in range(3)
        ]
    assert [r.status_code for r in burst] == [200, 200, 429, 429, 429]
    limited = burst[2]
    assert limited.headers["retry-after"] == "1"
    assert limited.json()["error"]["type"] == "rate_limit_error"
    assert later == [200, 200, 429]


def test_token_bucket_long_run_rate() -> None:
    bucket = TokenBucket(rps=5.0, now=0.0)
    allowed = sum(bucket.take(i * 0.01) for i in range(10_000))  # 100 rps for 100 s
    assert allowed == pytest.approx(5 * 100 + 5, abs=2)


def test_token_bucket_capacity_at_least_one() -> None:
    bucket = TokenBucket(rps=0.5, now=0.0)
    assert bucket.take(0.0) is True
    assert bucket.take(0.1) is False
    assert bucket.take(2.1) is True


async def test_latency_mode_adds_delay(env) -> None:
    t, app, admin, _ = env
    async with _client(app) as client, _client(admin) as adm:
        await adm.post("/admin/fault", json={"mode": "latency", "extra_ms": 400})
        await client.post("/v1/messages", json=BODY, headers=_hdr("l"))
    assert t.slept == [pytest.approx(model.latency_s(0, "req-l", 0.3, 0.5) + 0.4)]


async def test_reset_and_invalid_fault(env) -> None:
    _, _, admin, state = env
    async with _client(admin) as adm:
        bad = await adm.post("/admin/fault", json={"mode": "error", "status": 200, "rate": 1})
        unknown = await adm.post("/admin/fault", json={"mode": "explode"})
        await adm.post("/admin/fault", json={"mode": "error", "status": 503, "rate": 1})
        reset = await adm.post("/admin/reset")
        read_back = await adm.get("/admin/fault")
    assert bad.status_code == 400 and unknown.status_code == 400
    assert reset.json() == {"mode": "none"}
    assert read_back.json() == {"mode": "none"}
    assert state.mode.mode == "none"


async def test_admin_routes_absent_from_service_app(env) -> None:
    _, app, admin, _ = env
    async with _client(app) as client:
        assert (await client.post("/admin/reset")).status_code == 404
        assert (await client.get("/admin/fault")).status_code == 404
    assert "/v1/messages" not in {r.path for r in admin.routes}


async def test_span_has_output_tokens(span_capture) -> None:
    cap = span_capture("mock_llm")
    t = FakeTime()
    app, _, _ = create_apps(MockLlmSettings(), provider=cap.provider, sleep=t.sleep)
    async with _client(app) as client:
        data = (await client.post("/v1/messages", json=BODY, headers=_hdr(1))).json()
    (span,) = cap.spans()
    assert span.attributes["llm.output_tokens"] == data["usage"]["output_tokens"]
