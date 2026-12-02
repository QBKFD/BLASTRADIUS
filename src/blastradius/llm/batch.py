"""Message Batches path through the budget guard (D-060, D-128, D-175).

For each chunk: count every item's input tokens (free endpoint), size the chunk
so its summed worst case fits the remaining budget (`chunk_size`), reserve the
chunk all or nothing (`reserve_many`, api "batch"), write a state file, submit,
poll until the batch ends, then settle each succeeded item at batch price.

Errored, expired and canceled items: their reservation stays open and counted
(`mark_failed`, D-124) unless `release_unbilled` is set, because whether such
items are billed has not been checked against the provider (D-124, D-176). Each
such item is resubmitted once, as D-060 says (an infrastructure failure, not a
re-run of a model answer); a second failure is final and reported.

The state file (one per submitted chunk, under `state_dir`) holds the batch id
and the custom_id to reservation mapping, so a crashed driver can collect a
submitted batch with `collect_existing` instead of submitting it again.

Automatic retries stay off: the SDK client used here is built by
`anthropic_backend.make_sdk_client`, which refuses max_retries other than 0.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from blastradius.llm.budget import BudgetGuard, CapExceeded, LLMClient, LLMResponse, Reservation

ENDED = "ended"
UNBILLED_TYPES = ("errored", "expired", "canceled")


@dataclass(frozen=True)
class BatchItem:
    custom_id: str
    model: str
    max_tokens: int
    request: dict  # messages, system, output_config, ... (no model, no max_tokens)
    purpose: str


@dataclass(frozen=True)
class BatchResult:
    custom_id: str
    type: str  # succeeded, errored, expired, canceled
    response: LLMResponse | None = None
    error: str | None = None


class BatchBackend(Protocol):
    def submit(self, requests: list[dict]) -> str: ...

    def status(self, batch_id: str) -> str: ...

    def results(self, batch_id: str) -> Iterable[BatchResult]: ...


ResultSink = Callable[[BatchItem, LLMResponse | None, str | None], None]


@dataclass
class BatchSummary:
    submitted_batches: list[str] = field(default_factory=list)
    succeeded: int = 0
    failed_final: list[str] = field(default_factory=list)
    resubmitted: list[str] = field(default_factory=list)
    not_run: list[str] = field(default_factory=list)  # cap reached before submission
    cost_eur: float = 0.0


def _params(item: BatchItem) -> dict:
    return {"model": item.model, "max_tokens": item.max_tokens, **item.request}


def _state_path(state_dir: Path, batch_id: str) -> Path:
    return state_dir / f"{batch_id}.json"


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    tmp.replace(path)


def _reservation_from(d: dict) -> Reservation:
    return Reservation(**d)


def _collect(
    guard: BudgetGuard,
    backend: BatchBackend,
    batch_id: str,
    chunk: dict[str, tuple[BatchItem, Reservation]],
    sleep: Callable[[float], None],
    poll_s: float,
    release_unbilled: bool,
    summary: BatchSummary,
    on_result: ResultSink,
) -> list[tuple[BatchItem, str]]:
    """Wait for the batch, settle or fail each item; return (item, error) failures."""
    while backend.status(batch_id) != ENDED:
        sleep(poll_s)
    seen: set[str] = set()
    failures: list[tuple[BatchItem, str]] = []
    for res in backend.results(batch_id):
        if res.custom_id not in chunk or res.custom_id in seen:
            continue
        seen.add(res.custom_id)
        item, reservation = chunk[res.custom_id]
        if res.type == "succeeded" and res.response is not None:
            summary.cost_eur += guard.settle(
                reservation, res.response.usage, res.response.stop_reason
            )
            summary.succeeded += 1
            on_result(item, res.response, None)
            continue
        error = f"batch {res.type}: {res.error or ''}".strip()
        if release_unbilled and res.type in UNBILLED_TYPES:
            guard.release(reservation.id, error)
        else:
            guard.mark_failed(reservation.id, error)
        failures.append((item, error))
    for cid, (item, reservation) in chunk.items():
        if cid not in seen:
            error = "batch result missing"
            guard.mark_failed(reservation.id, error)
            failures.append((item, error))
    return failures


def run_batch_job(
    guard: BudgetGuard,
    counter: LLMClient,
    backend: BatchBackend,
    items: list[BatchItem],
    state_dir: Path,
    on_result: ResultSink,
    sleep: Callable[[float], None] = time.sleep,
    poll_s: float = 30.0,
    max_chunk: int = 1000,
    release_unbilled: bool = False,
    resubmit_failed: bool = True,
) -> BatchSummary:
    """Submit `items` in budget-sized chunks and deliver every answer to
    `on_result(item, response, None)`; a final failure is delivered as
    `on_result(item, None, error)`. Items left when the cap is reached are listed
    in `not_run` and not delivered."""
    if len({i.custom_id for i in items}) != len(items):
        raise ValueError("custom_id values must be unique")
    summary = BatchSummary()
    queue: list[tuple[BatchItem, int]] = [(i, 1) for i in items]
    counts: dict[str, int] = {}
    while queue:
        for item, _ in queue:
            if item.custom_id not in counts:
                counts[item.custom_id] = guard.count(counter, **_params(item))
        specs = [
            {
                "model": it.model,
                "api": "batch",
                "input_tokens": counts[it.custom_id],
                "max_tokens": it.max_tokens,
                "purpose": it.purpose,
            }
            for it, _ in queue
        ]
        n = min(guard.chunk_size(specs), max_chunk)
        if n == 0:
            summary.not_run = [it.custom_id for it, _ in queue]
            return summary
        head, queue = queue[:n], queue[n:]
        reservations = guard.reserve_many(specs[:n])
        chunk = {it.custom_id: (it, res) for (it, _), res in zip(head, reservations, strict=True)}
        attempt = {it.custom_id: a for it, a in head}
        requests = [{"custom_id": cid, "params": _params(it)} for cid, (it, _) in chunk.items()]
        pending = state_dir / f"pending-{reservations[0].id}.json"
        state = {
            "batch_id": None,
            "status": "submitting",
            "items": {
                cid: {"reservation": res.__dict__, "attempt": attempt[cid]}
                for cid, (_, res) in chunk.items()
            },
        }
        _write_state(pending, state)
        try:
            batch_id = backend.submit(requests)
        except Exception as exc:
            for _, res in chunk.values():
                guard.mark_failed(res.id, f"batch submit: {type(exc).__name__}: {exc}")
            raise
        state.update(batch_id=batch_id, status="submitted")
        _write_state(_state_path(state_dir, batch_id), state)
        pending.unlink()
        summary.submitted_batches.append(batch_id)
        failures = _collect(
            guard, backend, batch_id, chunk, sleep, poll_s, release_unbilled, summary,
            on_result,
        )  # fmt: skip
        state["status"] = "collected"
        _write_state(_state_path(state_dir, batch_id), state)
        for item, error in failures:
            if resubmit_failed and attempt[item.custom_id] == 1:
                summary.resubmitted.append(item.custom_id)
                queue.append((item, 2))
            else:
                summary.failed_final.append(item.custom_id)
                on_result(item, None, error)
    return summary


def collect_existing(
    guard: BudgetGuard,
    backend: BatchBackend,
    state_file: Path,
    items: dict[str, BatchItem],
    on_result: ResultSink,
    sleep: Callable[[float], None] = time.sleep,
    poll_s: float = 30.0,
    release_unbilled: bool = False,
) -> BatchSummary:
    """Collect a batch submitted by an earlier, interrupted driver (its reservations
    are already in the ledger). Failures are delivered, not resubmitted."""
    state = json.loads(state_file.read_text())
    if state.get("batch_id") is None:
        raise CapExceeded(
            f"{state_file} has no batch id (submission state unknown); its reservations "
            "stay open; check the provider console before releasing them"
        )
    chunk = {
        cid: (items[cid], _reservation_from(v["reservation"])) for cid, v in state["items"].items()
    }
    summary = BatchSummary(submitted_batches=[state["batch_id"]])
    failures = _collect(
        guard, backend, state["batch_id"], chunk, sleep, poll_s, release_unbilled, summary,
        on_result,
    )  # fmt: skip
    for item, error in failures:
        summary.failed_final.append(item.custom_id)
        on_result(item, None, error)
    state["status"] = "collected"
    _write_state(state_file, state)
    return summary


class AnthropicBatchBackend:
    """Message Batches API through the Anthropic SDK (client with retries off)."""

    def __init__(self, sdk_client: Any) -> None:
        if int(getattr(sdk_client, "max_retries", 1)) != 0:
            raise ValueError("SDK client must have max_retries 0")
        self.sdk = sdk_client

    def submit(self, requests: list[dict]) -> str:
        return self.sdk.messages.batches.create(requests=requests).id

    def status(self, batch_id: str) -> str:
        return self.sdk.messages.batches.retrieve(batch_id).processing_status

    def results(self, batch_id: str) -> Iterable[BatchResult]:
        from blastradius.llm.anthropic_backend import usage_from_sdk

        for r in self.sdk.messages.batches.results(batch_id):
            kind = r.result.type
            if kind == "succeeded":
                msg = r.result.message
                texts = [
                    b.text for b in getattr(msg, "content", None) or []
                    if getattr(b, "type", "") == "text"
                ]  # fmt: skip
                yield BatchResult(
                    r.custom_id,
                    kind,
                    LLMResponse(
                        usage=usage_from_sdk(msg.usage),
                        stop_reason=msg.stop_reason,
                        raw=msg,
                        text="".join(texts) if texts else None,
                    ),
                )
            else:
                err = getattr(r.result, "error", None)
                yield BatchResult(r.custom_id, kind, None, None if err is None else str(err))
