from __future__ import annotations

import asyncio

import fakeredis
import httpx
import pytest

from blastradius.gateway.app import GatewayDeps, GatewaySettings, create_app
from blastradius.gateway.retry import backoff_s, parse_retry_after

LLM_OK = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": "hello"}],
    "model": "mock-1",
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 3, "output_tokens": 1},
}


class Upstreams:
    """Scripted checker and mock_llm behind an httpx.MockTransport."""

    def __init__(self) -> None:
        self.checker: list = []  # each: dict body, int status, or Exception
        self.llm: list = []  # each: (status, headers) or Exception
        self.calls: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        assert request.headers["X-Request-Id"] == "rid-1"
        if request.url.path == "/classify":
            item = self.checker.pop(0) if self.checker else {"verdict": "allow", "score": 0.1}
            if isinstance(item, Exception):
                raise item
            if isinstance(item, int):
                return httpx.Response(item, json={"detail": "x"})
            return httpx.Response(200, json=item)
        if request.url.path == "/v1/messages":
            item = self.llm.pop(0) if self.llm else (200, {})
            if isinstance(item, Exception):
                raise item
            status, headers = item
            body = LLM_OK if status == 200 else {"type": "error", "error": {"type": "x"}}
            return httpx.Response(status, json=body, headers=headers)
        return httpx.Response(404)


class Env:
    def __init__(self, redis=None, provider=None, **settings) -> None:
        self.up = Upstreams()
        self.slept: list[float] = []
        self.redis = redis if redis is not None else fakeredis.FakeAsyncRedis()
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.up.handler))
        self.settings = GatewaySettings(
            checker_url="http://checker", llm_url="http://llm", **settings
        )
        self.app = create_app(
            self.settings,
            deps=GatewayDeps(redis=self.redis, http=http),
            provider=provider,
            sleep=self._sleep,
            wall_clock=lambda: 6000.0,
        )

    async def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    async def chat(self, prompt: str = "hi", client_id: str = "c1") -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as c:
            return await c.post(
                "/v1/chat",
                json={"client_id": client_id, "prompt": prompt},
                headers={"X-Request-Id": "rid-1"},
            )


async def test_allowed_request() -> None:
    env = Env()
    resp = await env.chat()
    assert resp.status_code == 200
    assert resp.json() == {"answer": "hello", "usage": {"input_tokens": 3, "output_tokens": 1}}
    assert resp.headers["X-Request-Id"] == "rid-1"
    assert env.up.calls == ["/classify", "/v1/messages"]
    assert await env.redis.get("rl:c1:100") == b"1"
    assert 0 < await env.redis.ttl("rl:c1:100") <= 120


async def test_blocked_prompt_skips_llm() -> None:
    env = Env()
    env.up.checker = [{"verdict": "block", "score": 1.2}]
    resp = await env.chat()
    assert resp.status_code == 403 and resp.json() == {"blocked": True}
    assert env.up.calls == ["/classify"]


async def test_redis_down_gives_503_before_other_calls() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    env = Env(redis=fakeredis.FakeAsyncRedis(server=server))
    resp = await env.chat()
    assert resp.status_code == 503 and resp.json() == {"error": "unavailable"}
    assert env.up.calls == []


class SlowPipe:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    def incr(self, key) -> None: ...

    def expire(self, key, ttl) -> None: ...

    async def execute(self):
        await asyncio.sleep(1.0)
        return [1, True]


class SlowRedis:
    def pipeline(self, transaction=True):
        return SlowPipe()


async def test_redis_timeout_gives_503() -> None:
    env = Env(redis=SlowRedis(), redis_timeout_s=0.02)
    resp = await env.chat()
    assert resp.status_code == 503
    assert env.up.calls == []


async def test_over_rate_limit_gives_429() -> None:
    env = Env(rate_limit_per_minute=2)
    statuses = [(await env.chat()).status_code for _ in range(3)]
    assert statuses == [200, 200, 429]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("eof"),
        500,
        503,
    ],
    ids=["connect", "timeout", "eof", "500", "503"],
)
async def test_checker_failure_fails_closed(failure) -> None:
    env = Env()
    env.up.checker = [failure]
    resp = await env.chat()
    assert resp.status_code == 403
    assert resp.json() == {"blocked": True}  # same body as a policy block
    assert env.up.calls == ["/classify"]


async def test_llm_503_not_retried() -> None:
    env = Env()
    env.up.llm = [(503, {})]
    resp = await env.chat()
    assert resp.status_code == 502 and resp.json() == {"error": "upstream"}
    assert env.up.calls.count("/v1/messages") == 1
    assert env.slept == []


async def test_llm_connection_error_gives_502() -> None:
    env = Env()
    env.up.llm = [httpx.ConnectError("refused")]
    assert (await env.chat()).status_code == 502


async def test_llm_429_retried_then_200() -> None:
    env = Env()
    env.up.llm = [(429, {}), (429, {}), (200, {})]
    resp = await env.chat()
    assert resp.status_code == 200
    assert env.up.calls.count("/v1/messages") == 3
    assert len(env.slept) == 2
    assert 0.16 <= env.slept[0] <= 0.24
    assert 0.32 <= env.slept[1] <= 0.48


async def test_llm_429_after_last_retry_gives_502() -> None:
    env = Env()
    env.up.llm = [(429, {"retry-after": "1"})] * 3
    resp = await env.chat()
    assert resp.status_code == 502
    assert env.up.calls.count("/v1/messages") == 3
    assert env.slept == [1.0, 1.0]


def test_backoff_bounds_and_determinism() -> None:
    for attempt, (lo, hi) in enumerate([(0.16, 0.24), (0.32, 0.48), (0.64, 0.96)]):
        waits = [backoff_s(f"r{i}", attempt, None) for i in range(500)]
        assert all(lo <= w <= hi for w in waits)
        assert waits == [backoff_s(f"r{i}", attempt, None) for i in range(500)]
    assert backoff_s("r", 5, None) == 1.0  # capped
    assert backoff_s("r", 0, "3") == 1.0  # Retry-After capped
    assert backoff_s("r", 0, "0.5") == 0.5
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") is None


async def test_span_attributes(span_capture) -> None:
    cap = span_capture("gateway")
    env = Env(provider=cap.provider)
    env.up.llm = [(429, {}), (200, {})]
    assert (await env.chat()).status_code == 200
    spans = {s.name: s for s in cap.spans()}
    assert spans["llm.call"].attributes["llm.attempts"] == 2
    assert spans["POST /v1/chat"].attributes["gateway.decision"] == "allowed"
    assert spans["POST /v1/chat"].attributes["gateway.request_id"] == "rid-1"
    assert spans["llm.call"].parent.span_id == spans["POST /v1/chat"].context.span_id


async def test_span_decision_blocked_and_error(span_capture) -> None:
    cap = span_capture("gateway")
    env = Env(provider=cap.provider)
    env.up.checker = [{"verdict": "block", "score": 1.0}]
    env.up.llm = [(503, {})]
    await env.chat()
    await env.chat()
    decisions = [s.attributes["gateway.decision"] for s in cap.spans() if s.name == "POST /v1/chat"]
    assert decisions == ["blocked", "error"]
