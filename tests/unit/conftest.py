"""Synthetic recordings shared by the RCA tests: one per fault plus a control."""

from __future__ import annotations

from pathlib import Path

import pytest

from blastradius.rca.synthetic import CONTROL, FAULT_IDS, SynthConfig, generate

SEED = 1


@pytest.fixture(scope="session")
def recordings(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("recordings")
    return {f: generate(SynthConfig(f, seed=SEED), root) for f in (*FAULT_IDS, CONTROL)}
