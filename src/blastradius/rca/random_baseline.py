"""Seeded random baseline, for reference only (PLAN.md stage 3; D-150).

Ranks the five candidate components in a random order and gives each component a
random fault type. Expected top-1 component accuracy 0.20 and top-3 0.60, the
chance levels in PLAN.md. Not in the primary test family.
"""

from __future__ import annotations

import random

from blastradius.rca.recording import View
from blastradius.rca.topology import COMPONENTS
from blastradius.rca.types import FAULT_TYPES, NO_FAULT, NONE, Candidate, Diagnosis

TYPES = tuple(t for t in FAULT_TYPES if t != NONE)


def diagnose(view: View, incident_time: float, seed: int = 0) -> Diagnosis:
    # Seeded by the incident time, so the same run always gets the same answer and
    # nothing about the run's content is used.
    rng = random.Random(f"random-baseline:{seed}:{incident_time:.6f}")
    order = [*COMPONENTS, NONE]
    rng.shuffle(order)
    candidates = [NO_FAULT if c == NONE else Candidate(c, rng.choice(TYPES)) for c in order]
    return Diagnosis(tuple(candidates))
