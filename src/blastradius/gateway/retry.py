"""Backoff for 429 retries from mock_llm (D-046)."""

from __future__ import annotations

import random


def parse_retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header in delta-seconds form; None otherwise."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def backoff_s(
    request_id: str,
    attempt: int,
    retry_after: str | None,
    base_s: float = 0.2,
    cap_s: float = 1.0,
    jitter: float = 0.2,
) -> float:
    """Wait before retry number `attempt + 1` (attempt counts from 0).

    Retry-After wins if present; otherwise base * 2^attempt with seeded jitter of
    plus or minus `jitter`. Capped at `cap_s` either way.
    """
    header = parse_retry_after(retry_after)
    if header is not None:
        return min(header, cap_s)
    rng = random.Random(f"backoff:{request_id}:{attempt}")
    wait = base_s * 2**attempt * rng.uniform(1 - jitter, 1 + jitter)
    return min(wait, cap_s)
