"""Test-set evaluation driver: subset drawing, resumable jobs and the report, with
synthetic recordings and a fake LLM client only. No network, no paid call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blastradius.eval.scoring import Truth
from blastradius.llm.budget import LLMResponse, Usage
from blastradius.scripts import evaluate as ev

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
        return LLMResponse(Usage(2000, 100, 0), "end_turn", text=ANSWER)


def _truth(rid: str, fid: str) -> Truth:
    if fid == "none":
        return Truth(rid, fid, "none", "none", True)
    return Truth(rid, fid, "redis", "unavailable", True)


def test_subset_is_stratified_and_seeded() -> None:
    truths = {
        f"r_{fid}_{i:02d}": _truth(f"r_{fid}_{i:02d}", fid)
        for fid in ("F1", "F2", "none")
        for i in range(15)
    }
    a = ev.draw_subset(truths)
    assert a == ev.draw_subset(dict(reversed(list(truths.items()))))
    assert sum(r.startswith("r_F1") for r in a) == 8
    assert sum(r.startswith("r_none") for r in a) == 12
    assert a != ev.draw_subset(truths, seed="other")
    with pytest.raises(ValueError):
        ev.draw_subset({k: v for k, v in truths.items() if k < "r_F1_05"})


def test_time_to_diagnosis_uses_smallest_correct_cut() -> None:
    truths = {"a": _truth("a", "F1"), "b": _truth("b", "F1"), "c": _truth("c", "F1")}
    right, wrong = [["redis", "unavailable"]], [["gateway", "unavailable"]]
    first_ok = {"a": 30.0, "b": 120.0, "c": None}
    recs = []
    for rid, ok_at in first_ok.items():
        for cut in ev.CUTS:
            good = ok_at is not None and cut >= ok_at
            recs.append(
                {
                    "run_id": rid,
                    "method": "m",
                    "view": "full",
                    "cut_s": cut,
                    "sample": 1,
                    "candidates": right if good else wrong,
                    "compute_s": 0.5,
                }
            )
    out = ev.time_to_diagnosis(recs, truths, set(truths))["m"]
    assert out["never_correct"] == 1 and out["median_s"] == 120.5
    recs = [r for r in recs if r["run_id"] != "a"]
    out = ev.time_to_diagnosis(recs, truths, set(truths))["m"]
    assert out["median_s"] is None and out["median_label"] == "> 120 s"


def test_end_to_end_with_fake_client(recordings: dict[str, Path], tmp_path: Path) -> None:
    root = next(iter(recordings.values())).parent
    out = tmp_path / "out"
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("")
    common = [
        "--out",
        str(out),
        "--ledger",
        str(ledger),
        "--prices",
        str(REPO / "llm_spend" / "prices.yaml"),
    ]
    out.mkdir()
    subset = sorted(p.name for p in recordings.values())[:4]
    (out / "subset.json").write_text(json.dumps({"runs": subset}))

    ev.main(["free", str(root), *common])
    free = json.loads((out / "free" / f"{recordings['F1'].name}.json").read_text())
    assert len(free) == len(ev.CUTS) * 2 * len(ev.FREE_METHODS)

    args = ev.argparse.Namespace(
        root=root,
        out=out,
        cap=1.5,
        jobs=None,
        ledger=ledger,
        prices=REPO / "llm_spend" / "prices.yaml",
        env=None,
    )
    client = FakeClient()
    ev.cmd_llm(args, client=client)
    n_all, n_sub = len(recordings), len(subset)
    assert len(client.requests) == 2 * n_all + 6 * n_sub
    models = [r["model"] for r in client.requests]
    assert models.count("claude-opus-5-5") == n_sub
    assert all(r["max_tokens"] == 8000 for r in client.requests)
    v2 = [r["messages"][0]["content"] for r in client.requests]
    assert all("Request span trees" in t for t in v2)  # variant V2 (D-171)

    ev.cmd_llm(args, client=client)  # resume: nothing is called again
    assert len(client.requests) == 2 * n_all + 6 * n_sub

    res = ev.report(root, out, REPO / "llm_spend" / "prices.yaml")
    assert res["family"] == ["statistical", "llm_haiku"]
    assert set(res["main"]["primary"]["tests"]) == {"statistical", "llm_haiku"}
    assert res["agreement"]["runs"] == n_sub
    assert res["llm_costs"]["llm_opus/full/120/s1"]["calls"] == n_sub
    md = (out / "results.md").read_text()
    assert "Primary comparison" in md and "Time to diagnosis" in md
