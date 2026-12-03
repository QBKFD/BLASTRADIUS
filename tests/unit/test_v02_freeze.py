"""The v0.2 frozen method settings (D-190) are the dev tuning selections
(D-188) as stored in results/tuning, and the frozen prompt hash matches."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from blastradius.rca import llm_method, rules, statistical
from blastradius.rca.topology import V02

ROOT = Path(__file__).resolve().parents[2]
FROZEN_PROMPT_SHA = "b9c94c808db464b9e0aa1bc0f92be352022952383d715cd3702f6a8c33c24f74"


def chosen(method: str, view: str) -> dict:
    tuning = json.loads((ROOT / "results/tuning/v02-dev-30001.json").read_text())
    (hit,) = [s for s in tuning["searches"] if s["method"] == method and s["view"] == view]
    return hit["chosen"]


def test_frozen_rules_and_statistical_are_the_dev_selection() -> None:
    for view in ("full", "app_only"):
        params = dataclasses.asdict(rules.V02_FROZEN_RULE_PARAMS)
        assert {k: params[k] for k in chosen("rules", view)} == chosen("rules", view)
        stat = dataclasses.asdict(statistical.V02_FROZEN_STAT_PARAMS[view])
        assert {k: stat[k] for k in chosen("statistical", view)} == chosen("statistical", view)
    assert rules.V02_FROZEN_RULE_PARAMS.independent_output_rules


def test_frozen_llm_variant_and_prompt_hash() -> None:
    tune = json.loads((ROOT / "results/tuning/v02-llm-dev-30001.json").read_text())
    assert tune["chosen"] == llm_method.V02_FROZEN_VARIANT
    sha = llm_method.prompt_sha256(llm_method.V02_FROZEN_VARIANT, V02)
    assert sha == tune["prompt_sha256"][tune["chosen"]] == FROZEN_PROMPT_SHA
