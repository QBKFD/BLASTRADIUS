"""LLM method: summary, prompt, parser, and a run through the budget guard with a
fake client only. No network, no SDK, no paid call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blastradius.eval import scoring
from blastradius.llm.budget import BudgetGuard, LLMResponse, Usage, load_prices
from blastradius.rca import llm_method, rules
from blastradius.rca.recording import APP_ONLY, FULL, load_incident_time, load_view
from blastradius.rca.topology import describe
from blastradius.rca.types import NO_FAULT, Candidate

REPO = Path(__file__).resolve().parents[2]
FAULT_WORDS = (
    "llm_outage_503",
    "redis_down",
    "llm_rate_limit_429",
    "checker_cpu_pressure",
    "checker_crash",
    "checker_bad_config",
    "stress-ng",
    "block_all",
    "docker kill",
    "injector",
)


def _answer(*pairs: tuple[str, str]) -> str:
    return json.dumps({"candidates": [{"component": c, "fault_type": t} for c, t in pairs]})


class FakeClient:
    max_retries = 0

    def __init__(self, text: str | None, stop_reason: str = "end_turn") -> None:
        self.text = text
        self.stop_reason = stop_reason
        self.requests: list[dict] = []

    def count_tokens(self, **request) -> int:
        return len(json.dumps(request)) // 4

    def create(self, **request) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(Usage(2000, 300, 200), self.stop_reason, text=self.text)


@pytest.fixture
def guard(tmp_path: Path) -> BudgetGuard:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("")
    return BudgetGuard(load_prices(REPO / "llm_spend" / "prices.yaml"), ledger)


def test_summary_fits_budget_and_has_no_fault_information(recordings: dict[str, Path]) -> None:
    for fault_id, run_dir in recordings.items():
        inc = load_incident_time(run_dir)
        for kind in (FULL, APP_ONLY):
            s = llm_method.build_summary(load_view(run_dir, kind), inc)
            assert s.estimated_tokens <= 20_000 and s.dropped == ()
            assert describe() in s.text
            assert all(w not in s.text for w in FAULT_WORDS)
            assert f" {fault_id} " not in s.text
            assert run_dir.name not in s.text


def test_app_only_summary_has_no_container_or_up_data(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F5"]
    text = llm_method.build_summary(load_view(run_dir, APP_ONLY), load_incident_time(run_dir)).text
    body = text.split("## Per-component values")[1]
    assert "d_present:" not in body and "d_cpu:" not in body and "m_up:" not in body
    full = llm_method.build_summary(load_view(run_dir, FULL), load_incident_time(run_dir)).text
    assert "m_up: 1.00 -> 0" in full


def test_summary_drops_low_priority_sections_then_truncates(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F3"]
    view, inc = load_view(run_dir, FULL), load_incident_time(run_dir)
    whole = llm_method.build_summary(view, inc)
    p = llm_method.SummaryParams(token_budget=whole.estimated_tokens - 50)
    s = llm_method.build_summary(view, inc, p)
    assert s.dropped == ("timeline",) and s.estimated_tokens <= p.token_budget
    tiny = llm_method.SummaryParams(token_budget=300)
    t = llm_method.build_summary(view, inc, tiny)
    assert t.dropped[-1] == "components (truncated)"
    assert t.estimated_tokens <= 300 and t.text.endswith("[truncated to fit the evidence budget]\n")


def test_summary_is_deterministic(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F1"]
    view, inc = load_view(run_dir, FULL), load_incident_time(run_dir)
    assert llm_method.build_summary(view, inc) == llm_method.build_summary(view, inc)


def test_request_settings_follow_d061(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F1"]
    req = llm_method.build_request(load_view(run_dir, FULL), load_incident_time(run_dir))
    assert req["model"] == "claude-haiku-5-5"
    assert req["max_tokens"] == 8000
    assert req["output_config"]["effort"] == "low"
    assert req["output_config"]["format"] == {
        "type": "json_schema",
        "schema": llm_method.ANSWER_SCHEMA,
    }
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(req)
    assert all(w not in req["system"] for w in FAULT_WORDS)
    assert len(llm_method.prompt_sha256()) == 64


def test_schema_has_only_supported_constraints() -> None:
    blob = json.dumps(llm_method.ANSWER_SCHEMA)
    for word in ("minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum"):
        assert word not in blob


@pytest.mark.parametrize(
    ("text", "stop", "reason"),
    [
        (_answer(("checker", "unavailable")), "max_tokens", "stop_reason max_tokens"),
        (_answer(("checker", "unavailable")), "refusal", "stop_reason refusal"),
        (None, "end_turn", "no text"),
        ("not json", "end_turn", "not JSON"),
        ("[]", "end_turn", "top level"),
        ('{"candidates": [], "x": 1}', "end_turn", "top level"),
        ('{"candidates": []}', "end_turn", "list of 1 to 5"),
        (_answer(*[("checker", "unavailable")] * 6), "end_turn", "list of 1 to 5"),
        ('{"candidates": [{"component": "checker"}]}', "end_turn", "exactly component"),
        (
            '{"candidates": [{"component": "checker", "fault_type": "x", "why": "y"}]}',
            "end_turn",
            "exactly component",
        ),
        ('{"candidates": [{"component": 1, "fault_type": "none"}]}', "end_turn", "strings"),
        (_answer(("host", "cpu_saturation")), "end_turn", "invalid candidate"),
        (_answer(("checker", "none")), "end_turn", "invalid candidate"),
        (_answer(("redis", "unavailable"), ("redis", "unavailable")), "end_turn", "invalid list"),
    ],
)
def test_parser_rejects(text, stop, reason) -> None:
    parsed = llm_method.parse_answer(text, stop)
    assert parsed.diagnosis is None and reason in parsed.failure


def test_parser_accepts_valid_answer() -> None:
    parsed = llm_method.parse_answer(
        _answer(("redis", "unavailable"), ("none", "none")), "end_turn"
    )
    assert parsed.failure is None
    assert parsed.diagnosis.candidates == (Candidate("redis", "unavailable"), NO_FAULT)


def test_diagnose_through_the_guard(recordings: dict[str, Path], guard: BudgetGuard) -> None:
    run_dir = recordings["F2"]
    client = FakeClient(_answer(("redis", "unavailable")))
    result = llm_method.diagnose_llm(
        load_view(run_dir, FULL), load_incident_time(run_dir), client, guard
    )
    assert result.diagnosis.top == Candidate("redis", "unavailable")
    assert result.usage.thinking_tokens == 200
    kinds = [json.loads(line)["kind"] for line in guard.ledger_path.read_text().splitlines()]
    assert kinds == ["reserve", "settle"]
    (req,) = client.requests
    assert req["output_config"]["effort"] == "low" and req["max_tokens"] == 8000


def test_failed_answers_score_as_wrong(recordings: dict[str, Path], guard: BudgetGuard) -> None:
    methods = {
        "rules": rules.diagnose,
        "llm_garbage": llm_method.make_method(FakeClient("I think it is redis"), guard),
        "llm_refused": llm_method.make_method(FakeClient(None, "refusal"), guard),
        "llm_cut": llm_method.make_method(FakeClient('{"candidates": [', "max_tokens"), guard),
    }
    records, truths = scoring.diagnose_runs(recordings.values(), methods, views=(FULL,))
    res = scoring.evaluate(records, truths, bootstrap_resamples=100)
    for name in ("llm_garbage", "llm_refused", "llm_cut"):
        r = res["methods"][name]["full"]
        assert r["failed"] == 7
        assert r["fault_runs"]["top1_component"]["k"] == 0
    errors = {r.error for r in records if r.method == "llm_refused"}
    assert errors == {"LLMAnswerError: stop_reason refusal"}
    # Every call went through the ledger: 3 methods x 7 runs, reserve + settle each.
    assert len(guard.ledger_path.read_text().splitlines()) == 3 * 7 * 2


def test_variants_add_one_block_each_and_leak_nothing(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F2"]
    inc = load_incident_time(run_dir)
    view = load_view(run_dir, FULL)
    v1 = llm_method.build_summary(view, inc).text
    v2 = llm_method.build_summary(view, inc, variant=llm_method.V2).text
    v3 = llm_method.build_summary(view, inc, variant=llm_method.V3).text
    assert v1 == llm_method.build_summary(view, inc, variant=llm_method.V1).text
    assert "## Request span trees" in v2 and "### shape 1:" in v2 and v2.startswith(v1.rstrip())
    assert "## Per-component before/after table" not in v2
    assert "| component | feature | baseline | incident | incident - baseline |" in v3
    assert "## Request span trees" not in v3
    assert v3.index("before/after table") < v3.index("## Per-component values")
    for text in (v2, v3):
        assert all(w not in text for w in FAULT_WORDS) and run_dir.name not in text
    with pytest.raises(ValueError):
        llm_method.build_summary(view, inc, variant="v4")


def test_span_trees_are_dropped_first_under_budget(recordings: dict[str, Path]) -> None:
    run_dir = recordings["F1"]
    inc = load_incident_time(run_dir)
    view = load_view(run_dir, FULL)
    full = llm_method.build_summary(view, inc, variant=llm_method.V2)
    small = llm_method.SummaryParams(token_budget=full.estimated_tokens - 10)
    s = llm_method.build_summary(view, inc, small, variant=llm_method.V2)
    assert s.dropped == ("span trees",) and "## Request span trees" not in s.text


def test_prompt_hash_per_variant() -> None:
    hashes = {v: llm_method.prompt_sha256(v) for v in llm_method.VARIANTS}
    assert len(set(hashes.values())) == 3
    assert hashes["v1"] == llm_method.prompt_sha256()
