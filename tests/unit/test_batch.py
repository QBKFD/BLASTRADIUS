"""Batch path through the budget guard (D-060, D-128, D-175). Fakes only."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from blastradius.llm.batch import (
    AnthropicBatchBackend,
    BatchItem,
    BatchResult,
    collect_existing,
    run_batch_job,
)
from blastradius.llm.budget import BudgetGuard, LLMResponse, ModelPrice, PriceTable, Usage

OPUS = "claude-opus-5-5"
PRICES = PriceTable(
    read_on="2026-11-25", usd_to_eur=1.0, margin=0.10,
    models={OPUS: ModelPrice(4.0, 20.0, 2.0, 10.0)},
)  # fmt: skip


class Counter:
    max_retries = 0

    def __init__(self, tokens: int = 10_000) -> None:
        self.tokens = tokens
        self.calls = 0

    def count_tokens(self, **request):
        self.calls += 1
        assert request["model"] == OPUS and "messages" in request
        return self.tokens


class FakeBackend:
    """Ends each batch after two polls. `plan[custom_id]` lists result types per
    submission ("succeeded", "errored", "missing")."""

    def __init__(self, plan: dict[str, list[str]] | None = None, fail_submit=False) -> None:
        self.plan = plan or {}
        self.batches: dict[str, list[dict]] = {}
        self.polls: dict[str, int] = {}
        self.fail_submit = fail_submit

    def submit(self, requests):
        if self.fail_submit:
            raise ConnectionError("network")
        bid = f"msgbatch_{len(self.batches) + 1}"
        self.batches[bid] = requests
        self.polls[bid] = 0
        return bid

    def status(self, bid):
        self.polls[bid] += 1
        return "ended" if self.polls[bid] >= 2 else "in_progress"

    def results(self, bid):
        for req in self.batches[bid]:
            cid = req["custom_id"]
            kinds = self.plan.get(cid, [])
            kind = kinds.pop(0) if kinds else "succeeded"
            if kind == "missing":
                continue
            if kind == "succeeded":
                usage = Usage(10_000, 100, 40)
                yield BatchResult(cid, kind, LLMResponse(usage, "end_turn", text="{}"))
            else:
                yield BatchResult(cid, kind, None, "overloaded")


def items(n: int) -> list[BatchItem]:
    return [
        BatchItem(f"r{i}", OPUS, 8000, {"messages": [{"role": "user", "content": "x"}]}, f"t:r{i}")
        for i in range(n)
    ]


def guard(tmp_path: Path, cap: float = 10.0) -> BudgetGuard:
    ledger = tmp_path / "ledger.jsonl"
    ledger.touch()
    return BudgetGuard(PRICES, ledger, cap_eur=cap)


def ledger_entries(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]


def sink():
    got: list[tuple[str, bool, str | None]] = []

    def on_result(item, response, error):
        got.append((item.custom_id, response is not None, error))

    return got, on_result


def test_happy_path_settles_at_batch_price(tmp_path: Path) -> None:
    g = guard(tmp_path)
    got, on_result = sink()
    backend = FakeBackend()
    sleeps: list[float] = []
    summary = run_batch_job(
        g, Counter(), backend, items(3), tmp_path / "state", on_result,
        sleep=sleeps.append, poll_s=5.0,
    )  # fmt: skip
    assert summary.succeeded == 3 and not summary.failed_final and sleeps == [5.0]
    assert sorted(got) == [("r0", True, None), ("r1", True, None), ("r2", True, None)]
    entries = ledger_entries(tmp_path)
    assert [e["kind"] for e in entries] == ["reserve"] * 3 + ["settle"] * 3
    assert all(e["api"] == "batch" for e in entries)
    # batch price: (10000 x 2 + 100 x 10) / 1e6 x 1.1
    assert entries[3]["cost_eur"] == pytest.approx(0.0231)
    assert summary.cost_eur == pytest.approx(3 * 0.0231)
    req = backend.batches["msgbatch_1"][0]
    assert req["params"]["model"] == OPUS and req["params"]["max_tokens"] == 8000
    state = json.loads((tmp_path / "state" / "msgbatch_1.json").read_text())
    assert state["status"] == "collected" and set(state["items"]) == {"r0", "r1", "r2"}
    assert not list((tmp_path / "state").glob("pending-*"))


def test_chunks_fit_the_remaining_budget_and_stop_at_the_cap(tmp_path: Path) -> None:
    # Worst case per item at batch price: (10000 x 2 + 8000 x 10) / 1e6 x 1.1 = 0.11
    g = guard(tmp_path, cap=0.15)
    got, on_result = sink()
    backend = FakeBackend()
    summary = run_batch_job(
        g, Counter(), backend, items(5), tmp_path / "s", on_result, sleep=lambda _: None
    )
    # Each settled item costs 0.0231. A chunk is sized on worst cases: the first
    # fits 1 (0.11 of 0.15); after it settles 0.0231 + 0.11 still fits; after two,
    # 0.0462 + 0.11 does not, so the rest is not run.
    assert [len(r) for r in backend.batches.values()] == [1, 1]
    assert summary.succeeded == 2 and summary.not_run == ["r2", "r3", "r4"]
    assert len(got) == 2
    assert g.state().committed_eur <= 0.15


def test_errored_item_stays_counted_and_is_resubmitted_once(tmp_path: Path) -> None:
    g = guard(tmp_path)
    got, on_result = sink()
    backend = FakeBackend({"r0": ["errored", "succeeded"], "r1": ["errored", "errored"]})
    summary = run_batch_job(
        g, Counter(), backend, items(2), tmp_path / "s", on_result, sleep=lambda _: None
    )
    assert summary.resubmitted == ["r0", "r1"] and summary.failed_final == ["r1"]
    assert ("r0", True, None) in got and ("r1", False, "batch errored: overloaded") in got
    kinds = [e["kind"] for e in ledger_entries(tmp_path)]
    assert kinds.count("fail") == 3 and "release" not in kinds
    assert len(g.state().open_ids) == 3  # failed reservations stay counted (D-124)


def test_release_unbilled_option(tmp_path: Path) -> None:
    g = guard(tmp_path)
    _, on_result = sink()
    backend = FakeBackend({"r0": ["expired", "succeeded"]})
    run_batch_job(
        g, Counter(), backend, items(1), tmp_path / "s", on_result,
        sleep=lambda _: None, release_unbilled=True,
    )  # fmt: skip
    kinds = [e["kind"] for e in ledger_entries(tmp_path)]
    assert kinds == ["reserve", "release", "reserve", "settle"]
    assert not g.state().open_ids


def test_missing_result_is_marked_failed(tmp_path: Path) -> None:
    g = guard(tmp_path)
    got, on_result = sink()
    run_batch_job(
        g, Counter(), FakeBackend({"r0": ["missing", "missing"]}), items(1), tmp_path / "s",
        on_result, sleep=lambda _: None,
    )  # fmt: skip
    assert got == [("r0", False, "batch result missing")]


def test_failed_submit_keeps_reservations_and_raises(tmp_path: Path) -> None:
    g = guard(tmp_path)
    _, on_result = sink()
    with pytest.raises(ConnectionError):
        run_batch_job(
            g, Counter(), FakeBackend(fail_submit=True), items(2), tmp_path / "s", on_result
        )
    kinds = [e["kind"] for e in ledger_entries(tmp_path)]
    assert kinds == ["reserve", "reserve", "fail", "fail"]
    assert len(list((tmp_path / "s").glob("pending-*.json"))) == 1


def test_collect_existing_after_a_crash(tmp_path: Path) -> None:
    g = guard(tmp_path)
    its = items(2)
    backend = FakeBackend()
    reservations = g.reserve_many(
        [{"model": OPUS, "api": "batch", "input_tokens": 10_000, "max_tokens": 8000,
          "purpose": i.purpose} for i in its]
    )  # fmt: skip
    bid = backend.submit([{"custom_id": i.custom_id, "params": {}} for i in its])
    state_file = tmp_path / "s" / f"{bid}.json"
    state_file.parent.mkdir()
    state_file.write_text(json.dumps({
        "batch_id": bid, "status": "submitted",
        "items": {i.custom_id: {"reservation": r.__dict__, "attempt": 1}
                  for i, r in zip(its, reservations, strict=True)},
    }))  # fmt: skip
    got, on_result = sink()
    summary = collect_existing(
        g, backend, state_file, {i.custom_id: i for i in its}, on_result, sleep=lambda _: None
    )
    assert summary.succeeded == 2 and len(got) == 2 and not g.state().open_ids
    assert json.loads(state_file.read_text())["status"] == "collected"


def test_anthropic_batch_backend_maps_sdk_objects() -> None:
    usage = SimpleNamespace(input_tokens=5, output_tokens=7, output_tokens_details=None,
                            cache_creation_input_tokens=0, cache_read_input_tokens=0)  # fmt: skip
    msg = SimpleNamespace(usage=usage, stop_reason="end_turn",
                          content=[SimpleNamespace(type="text", text="{}")])  # fmt: skip
    rows = [
        SimpleNamespace(custom_id="a", result=SimpleNamespace(type="succeeded", message=msg)),
        SimpleNamespace(custom_id="b", result=SimpleNamespace(type="errored", error="x")),
    ]
    created: list = []
    batches = SimpleNamespace(
        create=lambda requests: created.append(requests) or SimpleNamespace(id="mb_1"),
        retrieve=lambda bid: SimpleNamespace(processing_status="ended"),
        results=lambda bid: iter(rows),
    )
    sdk = SimpleNamespace(max_retries=0, messages=SimpleNamespace(batches=batches))
    backend = AnthropicBatchBackend(sdk)
    assert backend.submit([{"custom_id": "a", "params": {}}]) == "mb_1"
    assert backend.status("mb_1") == "ended"
    out = list(backend.results("mb_1"))
    assert out[0].response.usage.output_tokens == 7 and out[0].response.text == "{}"
    assert out[1].type == "errored" and out[1].error == "x"
    with pytest.raises(ValueError):
        AnthropicBatchBackend(SimpleNamespace(max_retries=2))
