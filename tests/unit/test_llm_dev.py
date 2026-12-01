"""Dev LLM runner: key reading, smoke and token commands with a fake client only.
No network, no SDK, no paid call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blastradius.llm.budget import CapExceeded, LLMResponse, Usage
from blastradius.scripts import llm_dev

REPO = Path(__file__).resolve().parents[2]
ANSWER = json.dumps({"candidates": [{"component": "redis", "fault_type": "unavailable"}]})


class FakeClient:
    max_retries = 0

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def count_tokens(self, **request) -> int:
        return len(json.dumps(request)) // 4

    def create(self, **request) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(Usage(2000, 300, 200), "end_turn", text=ANSWER)


def _args(tmp_path: Path, *extra: str) -> list[str]:
    ledger = tmp_path / "ledger.jsonl"
    if not ledger.exists():
        ledger.write_text("")
    return ["--out", str(tmp_path / "out"), "--ledger", str(ledger),
            "--prices", str(REPO / "llm_spend" / "prices.yaml"), *extra]  # fmt: skip


def test_read_api_key(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nANTHROPIC_API_KEY=sk-test-123\n")
    assert llm_dev.read_api_key(env) == "sk-test-123"
    env.write_text("ANTHROPIC_API_KEY=\n")
    with pytest.raises(RuntimeError) as exc:
        llm_dev.read_api_key(env)
    assert "sk-" not in str(exc.value)


def test_smoke_runs_pipeline_and_does_not_print_score(
    recordings: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    runs = [str(recordings[f]) for f in ("F1", "F5", "none")]
    client = FakeClient()
    status = llm_dev.main(["smoke", *runs, *_args(tmp_path, "--cap", "1.5")], client=client)
    assert [s["parsed"] for s in status] == [True] * 3
    assert all(s["scored"] and s["n_candidates"] == 1 for s in status)
    printed = capsys.readouterr().out
    assert "top1_component" not in printed and "redis" not in printed
    rec = json.loads((tmp_path / "out" / f"{recordings['F1'].name}.json").read_text())
    assert set(rec["score"]) >= {"top1_component", "top1_pair"}
    req = client.requests[0]
    assert req["model"] == "claude-haiku-5-5" and req["max_tokens"] == 8000
    assert req["output_config"]["effort"] == "low"
    ledger = (tmp_path / "ledger.jsonl").read_text().splitlines()
    assert sum(json.loads(x)["kind"] == "settle" for x in ledger) == 3


def test_tokens_records_usage_and_hides_diagnosis(
    recordings: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    argv = ["tokens", str(recordings["F2"]), *_args(tmp_path, "--cap", "1.5",
            "--model", "claude-opus-5-5")]  # fmt: skip
    status = llm_dev.main(argv, client=FakeClient())
    assert status[0]["input_tokens"] == 2000 and status[0]["thinking_tokens"] == 200
    assert "redis" not in capsys.readouterr().out


def test_cap_is_enforced(recordings: dict[str, Path], tmp_path: Path) -> None:
    # An Opus call reserves about EUR 0.18 for max_tokens alone, above this cap.
    argv = ["tokens", str(recordings["F2"]), *_args(tmp_path, "--cap", "0.05",
            "--model", "claude-opus-5-5")]  # fmt: skip
    client = FakeClient()
    with pytest.raises(CapExceeded):
        llm_dev.main(argv, client=client)
    assert client.requests == []


def test_tune_runs_each_variant_once_and_resumes_without_recalling(
    recordings: dict[str, Path], tmp_path: Path
) -> None:
    runs = [str(recordings[f]) for f in ("F1", "F2", "none")]
    client = FakeClient()
    (result,) = llm_dev.main(["tune", *runs, *_args(tmp_path, "--cap", "1.5")], client=client)
    assert len(client.requests) == 9
    assert set(result["variants"]) == {"v1", "v2", "v3"}
    rep = result["variants"]["v1"]
    assert rep["fault_runs"] == 2 and rep["controls"] == 1
    assert rep["top1_component"]["k"] == 1  # the fake always answers redis: F2 only
    assert rep["false_alarms"] == 1
    # same answers for all variants: tie on accuracy and alarms, broken by input tokens
    means = {v: r["input_tokens"]["mean"] for v, r in result["variants"].items()}
    assert result["chosen"] == min(means, key=lambda v: (means[v], v))
    again = FakeClient()
    llm_dev.main(["tune", *runs, *_args(tmp_path, "--cap", "1.5")], client=again)
    assert again.requests == []


def _rep(k: int, alarms: int, mean_in: float) -> dict:
    return {"top1_component": {"k": k}, "false_alarms": alarms, "input_tokens": {"mean": mean_in}}


def test_select_variant_order() -> None:
    assert llm_dev.select_variant({"v1": _rep(10, 0, 4000), "v2": _rep(11, 3, 9000),
                                   "v3": _rep(9, 0, 3000)}) == "v2"  # fmt: skip
    assert llm_dev.select_variant({"v1": _rep(10, 2, 4000), "v2": _rep(10, 1, 9000),
                                   "v3": _rep(10, 1, 5000)}) == "v3"  # fmt: skip
    assert llm_dev.select_variant({"v1": _rep(10, 1, 5000), "v2": _rep(10, 1, 5000),
                                   "v3": _rep(10, 1, 5000)}) == "v1"  # fmt: skip
