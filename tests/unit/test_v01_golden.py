"""v0.1 outputs must not change (D-179): every free method's candidates and every
LLM request body, on the synthetic recordings, for both views and all cuts,
equal the golden file written with the code before the v0.2 method changes.

Regenerate only on purpose (it changes what "v0.1" means):
  uv run python tests/unit/test_v01_golden.py
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

GOLDEN = Path(__file__).parent / "data" / "v01_golden.json"
CUTS = (15.0, 30.0, 60.0, 120.0)


def compute(recordings: dict[str, Path]) -> dict:
    from blastradius.rca import llm_method, random_baseline, rules, statistical
    from blastradius.rca.recording import VIEWS, load_incident_time, load_view

    out: dict = {
        "prompt_sha256": {v: llm_method.prompt_sha256(v) for v in llm_method.VARIANTS},
    }
    methods = (
        ("rules", rules.diagnose),
        ("statistical", statistical.diagnose),
        ("random", random_baseline.diagnose),
    )
    for fid, run_dir in sorted(recordings.items()):
        inc = load_incident_time(run_dir)
        for kind in VIEWS:
            for cut in CUTS:
                view = load_view(run_dir, kind, cut_s=cut)
                for name, fn in methods:
                    d = fn(view, inc)
                    out[f"{fid}|{kind}|{cut}|{name}"] = [
                        [c.component, c.fault_type] for c in d.candidates
                    ]
                for variant in llm_method.VARIANTS:
                    req = llm_method.build_request(view, inc, variant=variant)
                    blob = json.dumps(req, sort_keys=True).encode()
                    out[f"{fid}|{kind}|{cut}|llm_{variant}"] = hashlib.sha256(blob).hexdigest()
    return out


def test_v01_outputs_unchanged(recordings) -> None:
    expected = json.loads(GOLDEN.read_text())
    got = compute(recordings)
    diff = sorted(k for k in expected.keys() | got.keys() if expected.get(k) != got.get(k))
    assert not diff, diff[:10]


if __name__ == "__main__":
    from blastradius.rca.synthetic import CONTROL, FAULT_IDS, SynthConfig, generate

    with tempfile.TemporaryDirectory() as tmp:
        recs = {f: generate(SynthConfig(f, seed=1), Path(tmp)) for f in (*FAULT_IDS, CONTROL)}
        GOLDEN.write_text(json.dumps(compute(recs), indent=1, sort_keys=True) + "\n")
    print(f"wrote {GOLDEN}", file=sys.stderr)
