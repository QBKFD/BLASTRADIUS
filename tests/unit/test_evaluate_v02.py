"""v0.2 test-set driver (D-191) on mini v0.2 recordings, with a fake LLM client and
a fake batch backend. No network, no paid call."""

from __future__ import annotations

import json
from pathlib import Path

from v02_mini import write_run

from blastradius.llm.batch import BatchResult
from blastradius.llm.budget import LLMResponse, Usage
from blastradius.rca import rules, statistical
from blastradius.scripts import evaluate_v02 as ev

REPO = Path(__file__).resolve().parents[2]
ANSWER = json.dumps({"candidates": [{"component": "retriever", "fault_type": "misconfiguration"}]})
TRUTH = {"none": ("none", "none"), "block_drop": ("retriever", "misconfiguration"),
         "memory": ("worker", "memory_saturation")}  # fmt: skip


class FakeClient:
    max_retries = 0

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def count_tokens(self, **request) -> int:
        return len(json.dumps(request)) // 4

    def create(self, **request) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(Usage(2000, 100, 0), "end_turn", text=ANSWER)


class FakeBatch:
    def __init__(self) -> None:
        self.batches: dict[str, list[dict]] = {}

    def submit(self, requests):
        bid = f"b{len(self.batches)}"
        self.batches[bid] = requests
        return bid

    def status(self, bid):
        return "ended"

    def results(self, bid):
        for req in self.batches[bid]:
            yield BatchResult(
                req["custom_id"], "succeeded",
                LLMResponse(Usage(3000, 200, 50), "end_turn", text=ANSWER),
            )  # fmt: skip


def recordings(root: Path) -> list[Path]:
    runs = []
    for i, kind in enumerate(("none", "none", "block_drop", "memory")):
        run = write_run(root, f"r_{i}_{kind}", kind, seed=i)
        gt = json.loads((run / "ground_truth.json").read_text())
        comp, ftype = TRUTH[kind]
        gt.update(component=comp, fault_type=ftype, injection_verified=True)
        (run / "ground_truth.json").write_text(json.dumps(gt))
        runs.append(run)
    return runs


def test_v02_driver_end_to_end(tmp_path: Path, monkeypatch) -> None:
    root, out = tmp_path / "rec", tmp_path / "out"
    recordings(root)
    out.mkdir()
    ledger = tmp_path / "ledger.jsonl"
    ledger.touch()
    monkeypatch.setattr(ev, "SUBSET_PER_CONDITION", 1)
    args = ev.argparse.Namespace(
        root=root, out=out, cap=1.0, ledger=ledger,
        prices=REPO / "llm_spend" / "prices.yaml", env=None,
    )  # fmt: skip

    ev.cmd_subset(args)
    subset = json.loads((out / "subset.json").read_text())
    assert subset["counts"] == {"G09": 1, "G14": 1, "control_plain": 1}

    ev.cmd_free(args)
    free = json.loads((out / "free" / "r_2_block_drop.json").read_text())
    assert len(free) == 4 * 2 * 3 and all(r["error"] is None for r in free)

    client = FakeClient()
    ev.cmd_llm(args, client=client)
    assert len(client.requests) == 2 * 4 + 5 * 3
    text = client.requests[0]["messages"][0]["content"]
    assert "### retriever" in text and "### worker" in text  # topology v0.2
    ev.cmd_llm(args, client=client)  # resume: nothing called again
    assert len(client.requests) == 2 * 4 + 5 * 3

    backend = FakeBatch()
    ev.cmd_opus(args, client=client, backend=backend, sleep=lambda s: None)
    assert sum(len(b) for b in backend.batches.values()) == 4
    opus = json.loads((out / "llm/llm_opus/full-120-s1/r_3_memory.json").read_text())
    assert opus["api"] == "batch" and opus["candidates"][0][0] == "retriever"
    ev.cmd_opus(args, client=client, backend=backend, sleep=lambda s: None)
    assert len(backend.batches) == 1  # resume: nothing submitted again

    res = ev.report(root, out)
    assert res["family"] == ["statistical", "llm_haiku", "llm_opus"]
    assert res["primary"]["holm_tests"] == 6
    fams = {(t["family"], t["method"]) for t in res["primary"]["tests"].values()}
    assert ("false_alarm", "llm_opus") in fams and ("top1_component", "statistical") in fams
    assert res["per_control_type"]["rules"]["full"]["control_plain"]["n"] == 2
    assert res["main"]["random_baselines"]["top1_component"] == 1 / 7
    assert res["frozen"]["rules"]["block_shift"] == rules.V02_FROZEN_RULE_PARAMS.block_shift
    assert res["frozen"]["statistical"]["full"]["bin_s"] == (
        statistical.V02_FROZEN_STAT_PARAMS["full"].bin_s
    )
    md = (out / "results.md").read_text()
    assert "Primary comparisons" in md and "false_alarm" in md
