"""D-163: methods read only the incident time, the topology, the settle marker and
the view data. Manifest extras are for the scorer and audits only."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from blastradius.rca import recording
from blastradius.rca.recording import (
    METHOD_MANIFEST_FIELDS,
    VIEWS,
    load_incident_time,
    load_view,
)
from blastradius.rca.synthetic import SynthConfig, generate

EXTRAS = {
    "label": "dev",
    "run": {"index": 7, "load_start_host": 1.0, "recovery_end": 9e9},
    "reset": {"jaeger_restarted": True, "started": ["redis"]},
    "loadgen": {"requests": 123, "status_counts": {"503": 9}},
    "export": {"traces_written": 1},
    "checks": {"post_run_healthy": False, "container_changes": ["x: restarted"]},
    "flags": ["trace_completeness_below_0.99"],
    "trace_completeness": {"ratio": 0.5},
    "image_digests": {"gateway": "sha256:ff"},
    "seeds": {"load": 999},
}


@pytest.mark.parametrize("kind", VIEWS)
def test_manifest_extras_do_not_change_the_view(tmp_path: Path, kind: str) -> None:
    run = generate(SynthConfig(fault_id="F5", seed=2), tmp_path)
    before = load_view(run, kind)
    path = run / recording.MANIFEST_FILE
    manifest = json.loads(path.read_text())
    manifest.update(EXTRAS)
    path.write_text(json.dumps(manifest))
    assert load_view(run, kind) == before


def test_whitelist_is_settle_marker_and_loadgen_timeout() -> None:
    assert METHOD_MANIFEST_FIELDS == ("phases.settle_end", "loadgen_timeout_s")


def _field_names(view) -> dict[str, tuple[str, ...]]:
    out = {"View": tuple(f.name for f in dataclasses.fields(view))}
    for name in ("spans", "series", "requests", "docker", "vmstat"):
        items = getattr(view, name)
        if items:
            out[name] = tuple(f.name for f in dataclasses.fields(items[0]))
        else:
            out[name] = ()
    return out


@pytest.mark.parametrize("kind", VIEWS)
@pytest.mark.parametrize("fault", ["F2", "F5", "F6"])
def test_fault_and_control_views_have_same_fields_and_timing(
    tmp_path: Path, kind: str, fault: str
) -> None:
    f_run = generate(SynthConfig(fault_id=fault, seed=4), tmp_path / "f")
    c_run = generate(SynthConfig(fault_id="none", seed=4), tmp_path / "c")
    fv, cv = load_view(f_run, kind), load_view(c_run, kind)
    fi, ci = load_incident_time(f_run), load_incident_time(c_run)
    assert _field_names(fv) == _field_names(cv)
    assert (fv.docker is None) == (cv.docker is None)
    assert fv.end - fi == pytest.approx(cv.end - ci)  # both cut at incident + 120 s
    # Settle-to-incident timing: the synthetic generator seeds its jitter with the
    # fault id, so it is checked on the real runner instead
    # (test_experiment.test_fault_and_control_runs_same_manifest_keys_and_timing).
