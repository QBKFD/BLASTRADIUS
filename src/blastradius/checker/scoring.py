"""Policy loading, scoring and the fixed CPU work per request (D-073)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml

HASH_TERM_MAX = 0.3


@dataclass(frozen=True)
class Policy:
    version: str
    threshold: float
    keywords: dict[str, float]


class PolicyError(ValueError):
    pass


def parse_policy(raw: bytes) -> Policy:
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise PolicyError(f"invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyError("policy must be a mapping")
    try:
        version = str(data["version"])
        threshold = float(data["threshold"])
        keywords = {str(k).lower(): float(v) for k, v in dict(data["keywords"]).items()}
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(f"invalid policy: {exc}") from exc
    return Policy(version=version, threshold=threshold, keywords=keywords)


def load_policy(path: Path) -> tuple[Policy, str]:
    """Return the policy and the SHA-256 of the file bytes."""
    raw = path.read_bytes()
    return parse_policy(raw), hashlib.sha256(raw).hexdigest()


def hash_term(prompt: str) -> float:
    """Deterministic term in [0, HASH_TERM_MAX) from the prompt text."""
    digest = hashlib.sha256(prompt.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 * HASH_TERM_MAX


def score(prompt: str, policy: Policy) -> float:
    text = prompt.lower()
    keyword_sum = sum(w for k, w in policy.keywords.items() if k in text)
    return keyword_sum + hash_term(prompt)


def verdict(prompt_score: float, policy: Policy) -> str:
    return "block" if prompt_score >= policy.threshold else "allow"


def cpu_work(prompt: str, iterations: int) -> bytes:
    """Fixed CPU cost per request: chained SHA-256. Calibrated on the server."""
    digest = prompt.encode("utf-8")
    for _ in range(iterations):
        digest = hashlib.sha256(digest).digest()
    return digest
