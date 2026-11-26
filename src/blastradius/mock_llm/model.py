"""Deterministic latency and answers, keyed by request id (D-074)."""

from __future__ import annotations

import hashlib
import math
import random

WORDS = [
    "the",
    "system",
    "answers",
    "the",
    "question",
    "with",
    "a",
    "short",
    "plain",
    "text",
    "reply",
    "about",
    "the",
    "topic",
    "given",
    "in",
    "the",
    "prompt",
    "and",
    "lists",
    "a",
    "few",
    "points",
    "that",
    "may",
    "help",
    "the",
    "reader",
    "decide",
    "what",
    "to",
    "do",
    "next",
    "while",
    "keeping",
    "the",
    "tone",
    "neutral",
    "and",
    "the",
    "length",
    "modest",
]

MIN_WORDS = 20
MAX_WORDS = 120


def _rng(*parts: object) -> random.Random:
    return random.Random(":".join(str(p) for p in parts))


def latency_s(seed: int, request_id: str, median_s: float, sigma: float) -> float:
    """Lognormal latency: median * exp(sigma * z), z standard normal."""
    z = _rng("latency", seed, request_id).normalvariate(0.0, 1.0)
    return median_s * math.exp(sigma * z)


def unit_draw(*parts: object) -> float:
    """Uniform [0, 1) from a hash, for per-request fault decisions."""
    digest = hashlib.sha256(":".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def answer(request_id: str, max_tokens: int) -> tuple[str, int, str]:
    """Return (text, output_tokens, stop_reason). One word counts as one token."""
    rng = _rng("answer", request_id)
    n = rng.randint(MIN_WORDS, MAX_WORDS)
    words = [rng.choice(WORDS) for _ in range(n)]
    if n > max_tokens:
        return " ".join(words[:max_tokens]), max_tokens, "max_tokens"
    return " ".join(words), n, "end_turn"


def input_tokens(texts: list[str]) -> int:
    """Rough count: 4 characters per token, at least 1 per message."""
    return sum(max(1, len(t) // 4) for t in texts)


def message_id(request_id: str) -> str:
    return "msg_" + hashlib.sha256(request_id.encode()).hexdigest()[:24]
