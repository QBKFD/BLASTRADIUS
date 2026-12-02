"""LLM budget guard (PLAN.md budget section; D-054, D-055, D-062; D-122 to D-128).

Every LLM call goes through `BudgetGuard`. The guard:

- refuses everything if the ledger file is missing or does not parse;
- refuses a client whose automatic retries are not disabled;
- counts input tokens first and refuses a prompt of `max_input_tokens` (100k) or more;
- reserves the worst case (input tokens x input price + max_tokens x output price,
  at batch price for batch requests) and refuses if committed spend plus the
  reservation would exceed the cap;
- after the call, appends the actual usage and cost.

The ledger is append-only JSON lines. Committed spend = sum of settled costs + sum
of open reservations. A reservation whose call raised stays open (counted as
spent), because the guard cannot know whether the provider billed it. Only an
explicit `release` removes a reservation.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

CAP_EUR = 10.0  # project cap, raised from EUR 3 by D-175
MAX_INPUT_TOKENS = 100_000
# Multiplier on counted input tokens in the worst-case reservation (D-125).
INPUT_TOKEN_MARGIN = 1.0
APIS = ("standard", "batch")

DEFAULT_LEDGER = Path("llm_spend/ledger.jsonl")
DEFAULT_PRICES = Path("llm_spend/prices.yaml")


class BudgetError(RuntimeError):
    """Base class: the guard refused to make or record a call."""


class LedgerMissing(BudgetError):
    pass


class LedgerCorrupt(BudgetError):
    pass


class PromptTooLarge(BudgetError):
    pass


class CapExceeded(BudgetError):
    pass


class RetriesEnabled(BudgetError):
    pass


class UnknownModel(BudgetError):
    pass


# Prices


@dataclass(frozen=True)
class ModelPrice:
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    batch_input_usd_per_mtok: float
    batch_output_usd_per_mtok: float

    def per_mtok(self, api: str) -> tuple[float, float]:
        if api == "batch":
            return self.batch_input_usd_per_mtok, self.batch_output_usd_per_mtok
        return self.input_usd_per_mtok, self.output_usd_per_mtok


@dataclass(frozen=True)
class PriceTable:
    read_on: str
    usd_to_eur: float
    margin: float
    models: dict[str, ModelPrice]

    def cost_eur(self, model: str, api: str, input_tokens: int, output_tokens: int) -> float:
        if api not in APIS:
            raise ValueError(f"api must be one of {APIS}, got {api!r}")
        if model not in self.models:
            raise UnknownModel(f"no price for model {model!r}")
        inp, out = self.models[model].per_mtok(api)
        usd = (input_tokens * inp + output_tokens * out) / 1_000_000
        return usd * self.usd_to_eur * (1.0 + self.margin)


def load_prices(path: Path = DEFAULT_PRICES) -> PriceTable:
    raw = yaml.safe_load(Path(path).read_text())
    usd_to_eur = float(raw["usd_to_eur"])
    margin = float(raw["margin"])
    if usd_to_eur <= 0 or margin < 0:
        raise ValueError("usd_to_eur must be > 0 and margin >= 0")
    models = {}
    for model_id, p in raw["models"].items():
        price = ModelPrice(
            input_usd_per_mtok=float(p["input_usd_per_mtok"]),
            output_usd_per_mtok=float(p["output_usd_per_mtok"]),
            batch_input_usd_per_mtok=float(p["batch_input_usd_per_mtok"]),
            batch_output_usd_per_mtok=float(p["batch_output_usd_per_mtok"]),
        )
        if min(price.__dict__.values()) <= 0:
            raise ValueError(f"prices for {model_id} must be > 0")
        models[str(model_id)] = price
    return PriceTable(
        read_on=str(raw["read_on"]), usd_to_eur=usd_to_eur, margin=margin, models=models
    )


# Client protocol


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int  # includes thinking tokens
    thinking_tokens: int | None = None
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


@dataclass(frozen=True)
class LLMResponse:
    usage: Usage
    stop_reason: str | None
    raw: Any = None
    text: str | None = None  # concatenated text blocks of the answer


class LLMClient(Protocol):
    """What the guard needs from a backend. `max_retries` must be 0."""

    max_retries: int

    def count_tokens(self, **request: Any) -> int: ...

    def create(self, **request: Any) -> LLMResponse: ...


# Ledger


@dataclass(frozen=True)
class Reservation:
    id: str
    model: str
    api: str
    input_tokens: int
    max_tokens: int
    reserved_eur: float
    purpose: str


@dataclass(frozen=True)
class LedgerState:
    settled_eur: float
    open_reserved_eur: float
    open_ids: frozenset[str]
    n_settled: int

    @property
    def committed_eur(self) -> float:
        return self.settled_eur + self.open_reserved_eur


def _read_entries(path: Path) -> list[dict]:
    entries = []
    for n, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerCorrupt(f"{path}:{n}: not JSON") from exc
        if not isinstance(entry, dict) or "kind" not in entry or "id" not in entry:
            raise LedgerCorrupt(f"{path}:{n}: missing kind or id")
        entries.append(entry)
    return entries


def ledger_state(entries: Sequence[dict]) -> LedgerState:
    reserved: dict[str, float] = {}
    closed: set[str] = set()
    settled = 0.0
    n_settled = 0
    for e in entries:
        kind, rid = e["kind"], e["id"]
        if kind == "reserve":
            if rid in reserved:
                raise LedgerCorrupt(f"duplicate reservation {rid}")
            reserved[rid] = float(e["reserved_eur"])
        elif kind in ("settle", "release"):
            if rid not in reserved or rid in closed:
                raise LedgerCorrupt(f"{kind} for unknown or closed reservation {rid}")
            closed.add(rid)
            if kind == "settle":
                settled += float(e["cost_eur"])
                n_settled += 1
        elif kind == "fail":
            if rid not in reserved:
                raise LedgerCorrupt(f"fail for unknown reservation {rid}")
        else:
            raise LedgerCorrupt(f"unknown entry kind {kind!r}")
    open_ids = frozenset(set(reserved) - closed)
    return LedgerState(
        settled_eur=settled,
        open_reserved_eur=sum(reserved[r] for r in open_ids),
        open_ids=open_ids,
        n_settled=n_settled,
    )


class BudgetGuard:
    def __init__(
        self,
        prices: PriceTable,
        ledger_path: Path = DEFAULT_LEDGER,
        cap_eur: float = CAP_EUR,
        max_input_tokens: int = MAX_INPUT_TOKENS,
        input_token_margin: float = INPUT_TOKEN_MARGIN,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if input_token_margin < 1.0:
            raise ValueError("input_token_margin must be >= 1.0")
        self.prices = prices
        self.ledger_path = Path(ledger_path)
        self.cap_eur = cap_eur
        self.max_input_tokens = max_input_tokens
        self.input_token_margin = input_token_margin
        self.clock = clock

    # ledger access

    def _require_ledger(self) -> None:
        if not self.ledger_path.is_file():
            raise LedgerMissing(
                f"{self.ledger_path} is missing; no LLM call is made without the ledger"
            )

    @contextlib.contextmanager
    def _locked(self) -> Iterator[Any]:
        """Exclusive lock for read, check and append, so two processes cannot both
        reserve the last of the budget. Opened in append mode: never truncates."""
        self._require_ledger()
        with self.ledger_path.open("a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield f
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def _append(self, f: Any, entry: dict) -> None:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())

    def state(self) -> LedgerState:
        self._require_ledger()
        return ledger_state(_read_entries(self.ledger_path))

    # checks

    def check_client(self, client: Any) -> None:
        retries = getattr(client, "max_retries", None)
        if retries != 0:
            raise RetriesEnabled(f"client max_retries must be 0, got {retries!r}")

    def check_prompt_size(self, input_tokens: int) -> None:
        if input_tokens >= self.max_input_tokens:
            raise PromptTooLarge(
                f"prompt has {input_tokens} input tokens; limit is under {self.max_input_tokens}"
            )

    def worst_case_eur(self, model: str, api: str, input_tokens: int, max_tokens: int) -> float:
        padded = math.ceil(input_tokens * self.input_token_margin)
        return self.prices.cost_eur(model, api, padded, max_tokens)

    def count(self, client: LLMClient, **request: Any) -> int:
        """Count input tokens (free endpoint) and apply the size limit. Refuses
        before counting if the ledger is missing or retries are on."""
        self._require_ledger()
        self.check_client(client)
        n = int(client.count_tokens(**request))
        self.check_prompt_size(n)
        return n

    # reservations

    def _new_reservation(
        self, model: str, api: str, input_tokens: int, max_tokens: int, purpose: str
    ) -> Reservation:
        self.check_prompt_size(input_tokens)
        return Reservation(
            id=uuid.uuid4().hex,
            model=model,
            api=api,
            input_tokens=input_tokens,
            max_tokens=max_tokens,
            reserved_eur=self.worst_case_eur(model, api, input_tokens, max_tokens),
            purpose=purpose,
        )

    def reserve_many(self, items: Sequence[dict]) -> list[Reservation]:
        """Reserve several calls at once (a batch chunk). All or nothing: if the
        summed worst case does not fit, nothing is written. Each item has model,
        api, input_tokens, max_tokens and purpose."""
        new = [self._new_reservation(**item) for item in items]
        with self._locked() as f:
            st = ledger_state(_read_entries(self.ledger_path))
            total = sum(r.reserved_eur for r in new)
            if st.committed_eur + total > self.cap_eur:
                raise CapExceeded(
                    f"committed EUR {st.committed_eur:.6f} + reservation EUR {total:.6f} "
                    f"exceeds cap EUR {self.cap_eur:.2f}"
                )
            now = self.clock()
            for r in new:
                self._append(f, {"kind": "reserve", "ts": now, **r.__dict__})
        return new

    def reserve(
        self, *, model: str, api: str, input_tokens: int, max_tokens: int, purpose: str
    ) -> Reservation:
        item = {
            "model": model,
            "api": api,
            "input_tokens": input_tokens,
            "max_tokens": max_tokens,
            "purpose": purpose,
        }
        return self.reserve_many([item])[0]

    def chunk_size(self, items: Sequence[dict]) -> int:
        """How many items from the front of `items` fit in the remaining budget
        (D-062). Does not reserve anything."""
        remaining = self.cap_eur - self.state().committed_eur
        total = 0.0
        for n, item in enumerate(items):
            self.check_prompt_size(item["input_tokens"])
            total += self.worst_case_eur(
                item["model"], item["api"], item["input_tokens"], item["max_tokens"]
            )
            if total > remaining:
                return n
        return len(items)

    def settle(self, reservation: Reservation, usage: Usage, stop_reason: str | None) -> float:
        """Record actual usage for a reservation. Cache tokens, if any, are costed
        at the full input price (D-126)."""
        billed_input = (
            usage.input_tokens + usage.cache_creation_input_tokens + usage.cache_read_input_tokens
        )
        cost = self.prices.cost_eur(
            reservation.model, reservation.api, billed_input, usage.output_tokens
        )
        entry = {
            "kind": "settle",
            "id": reservation.id,
            "ts": self.clock(),
            "model": reservation.model,
            "api": reservation.api,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "thinking_tokens": usage.thinking_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "stop_reason": stop_reason,
            "cost_eur": cost,
            "exceeded_reservation": cost > reservation.reserved_eur,
        }
        with self._locked() as f:
            self._append(f, entry)
        return cost

    def mark_failed(self, reservation_id: str, error: str) -> None:
        """The call raised. The reservation stays open and counted (D-124)."""
        with self._locked() as f:
            self._append(
                f, {"kind": "fail", "id": reservation_id, "ts": self.clock(), "error": error}
            )

    def release(self, reservation_id: str, reason: str) -> None:
        """Remove an open reservation, only for an outcome known not to be billed
        (for example a batch item reported errored or expired, D-124)."""
        with self._locked() as f:
            st = ledger_state(_read_entries(self.ledger_path))
            if reservation_id not in st.open_ids:
                raise LedgerCorrupt(f"reservation {reservation_id} is not open")
            self._append(
                f, {"kind": "release", "id": reservation_id, "ts": self.clock(), "reason": reason}
            )

    # one standard call

    def call(
        self,
        client: LLMClient,
        *,
        model: str,
        max_tokens: int,
        purpose: str,
        api: str = "standard",
        **request: Any,
    ) -> LLMResponse:
        """Count, check, reserve, call, settle. Batch submission uses `count`,
        `chunk_size`, `reserve_many` and `settle` directly."""
        input_tokens = self.count(client, model=model, **request)
        res = self.reserve(
            model=model,
            api=api,
            input_tokens=input_tokens,
            max_tokens=max_tokens,
            purpose=purpose,
        )
        try:
            resp = client.create(model=model, max_tokens=max_tokens, **request)
        except Exception as exc:
            self.mark_failed(res.id, f"{type(exc).__name__}: {exc}")
            raise
        self.settle(res, resp.usage, resp.stop_reason)
        return resp
