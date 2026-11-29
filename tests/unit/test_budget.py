"""Budget guard tests. Fake clients only; no network, no SDK."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from blastradius.llm import anthropic_backend
from blastradius.llm.budget import (
    CAP_EUR,
    MAX_INPUT_TOKENS,
    BudgetGuard,
    CapExceeded,
    LedgerCorrupt,
    LedgerMissing,
    LLMResponse,
    ModelPrice,
    PriceTable,
    PromptTooLarge,
    RetriesEnabled,
    UnknownModel,
    Usage,
    load_prices,
)

REPO = Path(__file__).resolve().parents[2]
HAIKU = "claude-haiku-5-5"
OPUS = "claude-opus-5-5"
MSG = [{"role": "user", "content": "diagnose"}]


def prices(usd_to_eur: float = 1.0, margin: float = 0.10) -> PriceTable:
    return PriceTable(
        read_on="2026-11-25",
        usd_to_eur=usd_to_eur,
        margin=margin,
        models={
            HAIKU: ModelPrice(0.10, 0.50, 0.05, 0.25),
            OPUS: ModelPrice(4.0, 20.0, 2.0, 10.0),
        },
    )


class FakeClient:
    def __init__(
        self,
        input_tokens: int = 8000,
        output_tokens: int = 1500,
        thinking: int | None = 900,
        max_retries: int = 0,
        fail: Exception | None = None,
    ) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.thinking = thinking
        self.max_retries = max_retries
        self.fail = fail
        self.counted: list[dict] = []
        self.created: list[dict] = []

    def count_tokens(self, **request):
        self.counted.append(request)
        return self.input_tokens

    def create(self, **request):
        self.created.append(request)
        if self.fail is not None:
            raise self.fail
        return LLMResponse(
            usage=Usage(self.input_tokens, self.output_tokens, self.thinking),
            stop_reason="end_turn",
        )


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    path = tmp_path / "ledger.jsonl"
    path.write_text("")
    return path


def entries(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_committed_price_file_matches_plan() -> None:
    table = load_prices(REPO / "llm_spend" / "prices.yaml")
    assert table.margin == pytest.approx(0.10)
    assert table.models[HAIKU] == ModelPrice(0.10, 0.50, 0.05, 0.25)
    assert table.models[OPUS] == ModelPrice(4.0, 20.0, 2.0, 10.0)
    assert (REPO / "llm_spend" / "ledger.jsonl").is_file()


def test_cost_uses_rate_margin_and_batch_price() -> None:
    t = prices(usd_to_eur=0.9, margin=0.10)
    # 8k in, 1.5k out on Opus standard: USD 0.032 + 0.030 = 0.062
    assert t.cost_eur(OPUS, "standard", 8000, 1500) == pytest.approx(0.062 * 0.9 * 1.1)
    assert t.cost_eur(OPUS, "batch", 8000, 1500) == pytest.approx(0.031 * 0.9 * 1.1)
    with pytest.raises(UnknownModel):
        t.cost_eur("claude-other", "standard", 1, 1)


def test_call_logs_reservation_and_actual_usage(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    client = FakeClient()
    guard.call(client, model=HAIKU, max_tokens=8000, purpose="dev:r_1", messages=MSG)
    reserve, settle = entries(ledger)
    assert reserve["kind"] == "reserve" and settle["kind"] == "settle"
    assert reserve["id"] == settle["id"]
    # worst case: 8000 x 0.10 + 8000 x 0.50 per million, x 1.1
    assert reserve["reserved_eur"] == pytest.approx((8000 * 0.10 + 8000 * 0.50) / 1e6 * 1.1)
    assert settle["input_tokens"] == 8000
    assert settle["output_tokens"] == 1500
    assert settle["thinking_tokens"] == 900
    assert settle["cost_eur"] == pytest.approx((8000 * 0.10 + 1500 * 0.50) / 1e6 * 1.1)
    assert settle["exceeded_reservation"] is False
    st = guard.state()
    assert st.open_ids == frozenset()
    assert st.committed_eur == pytest.approx(settle["cost_eur"])


def test_missing_ledger_blocks_everything(tmp_path: Path) -> None:
    guard = BudgetGuard(prices(), tmp_path / "nope.jsonl")
    client = FakeClient()
    with pytest.raises(LedgerMissing):
        guard.call(client, model=HAIKU, max_tokens=100, purpose="x", messages=MSG)
    with pytest.raises(LedgerMissing):
        guard.reserve(model=HAIKU, api="standard", input_tokens=10, max_tokens=10, purpose="x")
    assert client.counted == [] and client.created == []
    assert not (tmp_path / "nope.jsonl").exists()  # never created by the guard


@pytest.mark.parametrize("n", [MAX_INPUT_TOKENS, MAX_INPUT_TOKENS + 1])
def test_prompt_of_100k_tokens_or_more_is_refused(ledger: Path, n: int) -> None:
    guard = BudgetGuard(prices(), ledger)
    client = FakeClient(input_tokens=n)
    with pytest.raises(PromptTooLarge):
        guard.call(client, model=HAIKU, max_tokens=100, purpose="x", messages=MSG)
    assert client.created == []
    assert entries(ledger) == []


def test_prompt_just_under_limit_is_allowed(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    client = FakeClient(input_tokens=MAX_INPUT_TOKENS - 1)
    guard.call(client, model=HAIKU, max_tokens=100, purpose="x", messages=MSG)
    assert len(client.created) == 1


def test_client_with_retries_is_refused(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    for client in (FakeClient(max_retries=2), types.SimpleNamespace()):
        with pytest.raises(RetriesEnabled):
            guard.call(client, model=HAIKU, max_tokens=100, purpose="x", messages=MSG)
    assert entries(ledger) == []


def test_call_that_would_exceed_cap_is_refused(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    # Opus worst case at 8k in, 8000 out: (8000 x 4 + 8000 x 20) / 1e6 x 1.1 = EUR 0.2112
    spent = CAP_EUR - 0.2
    ledger.write_text(
        json.dumps({"kind": "reserve", "id": "a", "reserved_eur": spent})
        + "\n"
        + json.dumps({"kind": "settle", "id": "a", "cost_eur": spent})
        + "\n"
    )
    client = FakeClient()
    with pytest.raises(CapExceeded):
        guard.call(client, model=OPUS, max_tokens=8000, purpose="x", messages=MSG)
    assert client.created == []
    assert len(entries(ledger)) == 2
    # A smaller worst case still fits.
    guard.call(client, model=HAIKU, max_tokens=8000, purpose="x", messages=MSG)
    assert len(client.created) == 1


def test_cap_counts_open_reservations(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger, cap_eur=0.5)
    guard.reserve(model=OPUS, api="standard", input_tokens=8000, max_tokens=8000, purpose="a")
    guard.reserve(model=OPUS, api="standard", input_tokens=8000, max_tokens=8000, purpose="b")
    with pytest.raises(CapExceeded):  # 3 x 0.2112 > 0.5
        guard.reserve(model=OPUS, api="standard", input_tokens=8000, max_tokens=8000, purpose="c")


def test_failed_call_keeps_reservation_counted(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    client = FakeClient(fail=TimeoutError("read timeout"))
    with pytest.raises(TimeoutError):
        guard.call(client, model=OPUS, max_tokens=8000, purpose="x", messages=MSG)
    kinds = [e["kind"] for e in entries(ledger)]
    assert kinds == ["reserve", "fail"]
    st = guard.state()
    assert len(st.open_ids) == 1
    assert st.committed_eur == pytest.approx(0.2112)
    guard.release(next(iter(st.open_ids)), "checked console: not billed")
    assert guard.state().committed_eur == 0.0


def test_batch_reservation_is_all_or_nothing_and_chunked(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger, cap_eur=0.35)
    item = {"model": OPUS, "api": "batch", "input_tokens": 8000, "max_tokens": 8000}
    items = [dict(item, purpose=f"test:{i}") for i in range(5)]
    # Batch worst case per item: (8000 x 2 + 8000 x 10) / 1e6 x 1.1 = 0.1056
    assert guard.chunk_size(items) == 3
    with pytest.raises(CapExceeded):
        guard.reserve_many(items)
    assert entries(ledger) == []
    chunk = guard.reserve_many(items[:3])
    assert guard.chunk_size(items[3:]) == 0
    for r in chunk[:2]:
        guard.settle(r, Usage(8000, 1500, 800), "end_turn")
    guard.release(chunk[2].id, "batch result expired")
    # Actual cost freed room: 2 x 0.0319 settled.
    assert guard.state().committed_eur == pytest.approx(2 * (8000 * 2 + 1500 * 10) / 1e6 * 1.1)
    assert guard.chunk_size(items[3:]) == 2


def test_ledger_is_append_only(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    client = FakeClient()
    guard.call(client, model=HAIKU, max_tokens=100, purpose="a", messages=MSG)
    before = ledger.read_text()
    guard.call(client, model=HAIKU, max_tokens=100, purpose="b", messages=MSG)
    after = ledger.read_text()
    assert after.startswith(before) and len(after) > len(before)


@pytest.mark.parametrize(
    "content",
    [
        "not json\n",
        json.dumps({"kind": "settle", "id": "x", "cost_eur": 0.1}) + "\n",
        json.dumps({"kind": "reserve", "id": "x", "reserved_eur": 0.1})
        + "\n"
        + json.dumps({"kind": "reserve", "id": "x", "reserved_eur": 0.1})
        + "\n",
        json.dumps({"kind": "other", "id": "x"}) + "\n",
    ],
)
def test_corrupt_ledger_blocks_calls(ledger: Path, content: str) -> None:
    ledger.write_text(content)
    client = FakeClient()
    with pytest.raises(LedgerCorrupt):
        BudgetGuard(prices(), ledger).call(
            client, model=HAIKU, max_tokens=100, purpose="x", messages=MSG
        )
    assert client.created == []


def test_settle_flags_actual_above_reservation(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger)
    client = FakeClient(input_tokens=1000)
    res = guard.reserve(model=HAIKU, api="standard", input_tokens=1000, max_tokens=10, purpose="x")
    guard.settle(res, Usage(input_tokens=5000, output_tokens=10), "end_turn")
    assert entries(ledger)[-1]["exceeded_reservation"] is True
    assert client.created == []


def test_input_token_margin_pads_reservation(ledger: Path) -> None:
    guard = BudgetGuard(prices(), ledger, input_token_margin=1.5)
    res = guard.reserve(model=HAIKU, api="standard", input_tokens=1000, max_tokens=0, purpose="x")
    assert res.reserved_eur == pytest.approx(1500 * 0.10 / 1e6 * 1.1)


# Anthropic backend, against a fake module standing in for the SDK.


class _FakeMessages:
    def __init__(self) -> None:
        self.count_params: dict = {}

    def count_tokens(self, **params):
        self.count_params = params
        return types.SimpleNamespace(input_tokens=42)

    def create(self, **params):
        usage = types.SimpleNamespace(
            input_tokens=42,
            output_tokens=30,
            output_tokens_details=types.SimpleNamespace(thinking_tokens=20),
            cache_creation_input_tokens=None,
            cache_read_input_tokens=0,
        )
        return types.SimpleNamespace(usage=usage, stop_reason="end_turn")


class _FakeAnthropic:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.max_retries = kwargs["max_retries"]
        self.messages = _FakeMessages()


def test_anthropic_backend_disables_retries_and_reads_usage(
    ledger: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=_FakeAnthropic))
    sdk = anthropic_backend.make_sdk_client(api_key="test")
    assert sdk.kwargs["max_retries"] == 0
    with pytest.raises(RetriesEnabled):
        anthropic_backend.make_sdk_client(max_retries=2)
    backend = anthropic_backend.AnthropicBackend(sdk)
    guard = BudgetGuard(prices(), ledger)
    resp = guard.call(
        backend,
        model=HAIKU,
        max_tokens=8000,
        purpose="x",
        messages=MSG,
        output_config={"effort": "low"},
    )
    assert "max_tokens" not in sdk.messages.count_params
    assert resp.usage == Usage(42, 30, 20, 0, 0)
    assert entries(ledger)[-1]["thinking_tokens"] == 20


def test_real_sdk_client_is_built_without_retries() -> None:
    """The installed anthropic package (uv.lock) builds a client offline; no request."""
    import pytest

    from blastradius.llm.anthropic_backend import AnthropicBackend, make_sdk_client

    client = make_sdk_client(api_key="dummy-key-for-unit-test")
    assert client.max_retries == 0
    assert AnthropicBackend(client).max_retries == 0
    with pytest.raises(Exception, match="max_retries"):
        make_sdk_client(api_key="dummy-key-for-unit-test", max_retries=2)
