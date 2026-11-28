# Decisions on branch rca-methods

Decisions made on the `rca-methods` branch (stage 3 groundwork: LLM budget guard,
recording loader, rule baseline, statistical method). They are renumbered into
DECISIONS.md when the branch merges. Same conventions as DECISIONS.md: date, before
or after results, source (owner or proposed).

All entries: 2026-11-28, before results, proposed. No recording from the real
system was read on this branch; every test uses synthetic recordings. No threshold
below was fitted to data; each is a named parameter with a default, to be tuned on
dev runs only.

## LLM budget guard

### R-01 Ledger entry kinds and committed spend
- Ledger `llm_spend/ledger.jsonl` (committed, empty at start), append-only JSON
  lines, one of four kinds: `reserve` (worst case before a call), `settle` (actual
  usage and cost), `fail` (the call raised), `release` (reservation removed).
- Committed spend = settled costs + open reservations. A call is refused if
  committed + new worst case > EUR 3.
- The guard never creates or rewrites the ledger. A missing file or any line that
  does not parse, or an entry that references an unknown or already closed
  reservation, blocks every call (including token counting).
- Read, check and append happen under an exclusive `flock`, so two processes cannot
  both reserve the last of the budget. Each append is flushed and fsynced.

### R-02 Price file and exchange rate
- `llm_spend/prices.yaml`: USD per million tokens, standard and batch, for
  `claude-haiku-5-5` (0.10 / 0.50, batch 0.05 / 0.25) and `claude-opus-5-5` (4 / 20,
  batch 2 / 10), from PLAN.md (read 2026-11-25); they also match the model table in
  the Claude API reference (cached 2026-11-03). Margin 10%.
- `usd_to_eur` is set to 1.0 as a placeholder. PLAN.md asks for a fixed rate in
  this file but gives none. 1.0 is above recent EUR per USD rates, so EUR cost is
  overstated (stricter cap). **Owner to set the rate.**
- Haiku 5.5 costs more above 100k input tokens; the guard refuses those prompts, so
  the file holds only the lower band.

### R-03 A failed call stays counted; release only when known not billed
- If the call raises (timeout, connection error, API error), a `fail` entry is
  written and the reservation stays open, counted at its worst case. The guard
  cannot tell whether the provider billed it.
- `release` removes an open reservation. It is meant for outcomes known not to be
  billed (a batch item reported `errored` or `expired`, or a call checked in the
  provider console). Whether errored and expired batch items are unbilled was not
  checked on this branch; check before relying on it.

### R-04 Reservation uses counted input tokens, margin parameter 1.0
- Worst case = ceil(counted input x `input_token_margin`) x input price +
  `max_tokens` x output price. Default margin 1.0, which is PLAN.md as written.
- If actual cost ends above the reservation (input count differs from the count
  endpoint), the `settle` entry has `exceeded_reservation: true`. If this shows up
  on dev calls, raise the margin.

### R-05 Cache tokens costed at full input price
- No prompt caching is planned. If a response reports cache write or read tokens,
  they are added to input tokens at the full input price. This overstates cost.

### R-06 Backend protocol; Anthropic SDK not added yet
- The guard talks to a small protocol: `max_retries`, `count_tokens(**request)`,
  `create(**request)` returning usage and stop reason. A client whose `max_retries`
  is not 0, or that has no such attribute, is refused.
- `AnthropicBackend` wraps the SDK; `make_sdk_client` always passes
  `max_retries=0`. The `anthropic` package is imported only there and is not added to
  `pyproject.toml` on this branch, to keep `uv.lock` free of conflicts with main.
  It is tested against a fake module only.
- Fields sent to the token counting endpoint: model, messages, system, tools,
  output_config. Whether `count_tokens` accepts `output_config` (and counts the
  structured output schema) was not checked; check on the first dev call.
- Thinking tokens are read from `usage.output_tokens_details.thinking_tokens`, and
  are already part of `output_tokens`.

### R-07 Batch chunks
- `chunk_size(items)` returns how many items from the front fit in the remaining
  budget; `reserve_many(items)` reserves a chunk all or nothing. Batch submission
  itself is not written yet.
