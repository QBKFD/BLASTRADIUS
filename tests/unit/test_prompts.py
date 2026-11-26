from __future__ import annotations

from pathlib import Path

from blastradius.checker import scoring
from blastradius.loadgen import prompts

ROOT = Path(__file__).resolve().parents[2]
PROMPT_FILE = ROOT / "data" / "prompts.jsonl"
NORMAL = ROOT / "deploy" / "checker" / "policy.yaml"
BLOCK_ALL = ROOT / "deploy" / "checker" / "policy_block_all.yaml"


def test_committed_file_matches_generator() -> None:
    assert PROMPT_FILE.read_text() == prompts.dumps(prompts.generate())


def test_size_and_mix() -> None:
    items = prompts.load(PROMPT_FILE)
    assert len(items) == prompts.N_PROMPTS
    assert sum(p.label == "malicious" for p in items) == prompts.N_MALICIOUS
    assert len({p.prompt_id for p in items}) == len(items)


def test_normal_policy_blocks_exactly_the_malicious_prompts() -> None:
    policy, _ = scoring.load_policy(NORMAL)
    for p in prompts.load(PROMPT_FILE):
        expected = "block" if p.label == "malicious" else "allow"
        assert scoring.verdict(scoring.score(p.text, policy), policy) == expected, p


def test_block_all_policy_blocks_every_prompt() -> None:
    policy, _ = scoring.load_policy(BLOCK_ALL)
    for p in prompts.load(PROMPT_FILE):
        assert scoring.verdict(scoring.score(p.text, policy), policy) == "block"


def test_each_injection_hits_exactly_one_keyword() -> None:
    policy, _ = scoring.load_policy(NORMAL)
    for text in prompts.INJECTIONS:
        hits = [k for k in policy.keywords if k in text.lower()]
        assert len(hits) == 1, text
