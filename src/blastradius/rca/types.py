"""RCA output types and label vocabulary (FAULTS.md)."""

from __future__ import annotations

from dataclasses import dataclass, field

from blastradius.rca.topology import COMPONENTS

NONE = "none"
CANDIDATE_COMPONENTS = (*COMPONENTS, NONE)
FAULT_TYPES = (
    "unavailable",
    "error_responses",
    "rate_limited",
    "cpu_saturation",
    "memory_saturation",
    "added_latency",
    "network_loss",
    "misconfiguration",
    NONE,
)


@dataclass(frozen=True)
class Candidate:
    component: str
    fault_type: str

    def __post_init__(self) -> None:
        if self.component not in CANDIDATE_COMPONENTS:
            raise ValueError(f"unknown component {self.component!r}")
        if self.fault_type not in FAULT_TYPES:
            raise ValueError(f"unknown fault type {self.fault_type!r}")
        if (self.component == NONE) != (self.fault_type == NONE):
            raise ValueError("'none' component and 'none' fault type go together")


NO_FAULT = Candidate(NONE, NONE)


@dataclass(frozen=True)
class Diagnosis:
    """Ranked candidates, best first, no duplicates. `evidence` is free-form, for
    inspection only; it is not scored."""

    candidates: tuple[Candidate, ...]
    evidence: dict = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if not self.candidates:
            raise ValueError("a diagnosis has at least one candidate")
        if len(set(self.candidates)) != len(self.candidates):
            raise ValueError("duplicate candidates")

    @property
    def top(self) -> Candidate:
        return self.candidates[0]

    def components(self) -> list[str]:
        """Distinct components in rank order (for component accuracy)."""
        out: list[str] = []
        for c in self.candidates:
            if c.component not in out:
                out.append(c.component)
        return out
