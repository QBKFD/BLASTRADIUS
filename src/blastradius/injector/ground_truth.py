"""Ground truth record, as specified in FAULTS.md."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path


def utc_iso(ts: float | None) -> str | None:
    """Unix seconds to 2026-01-01T00:00:00.120000Z."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class GroundTruth:
    run_id: str
    fault_id: str
    fault_name: str
    difficulty: str
    component: str
    fault_type: str
    params: dict = field(default_factory=dict)
    inject_issued_at: str | None = None
    inject_confirmed_at: str | None = None
    revert_issued_at: str | None = None
    revert_confirmed_at: str | None = None
    injection_verified: bool = False
    injector_git_sha: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2) + "\n"

    def write(self, run_dir: Path) -> Path:
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / "ground_truth.json"
        path.write_text(self.to_json())
        return path
