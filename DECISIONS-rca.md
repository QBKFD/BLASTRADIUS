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

## Recording loader and views

### R-08 Trace file format expected by the loader
- `traces.jsonl.gz`: one JSON object per line, either a Jaeger api_v3 response
  (`{"result": {"resourceSpans": [...]}}`, as returned by `jaeger.py`) or a bare
  `{"resourceSpans": [...]}`. The stage 2 recorder decides how lines are cut (per
  trace or per query); the loader keeps each (trace id, span id) once, since a
  trace is returned once for every service queried.
- Span kind and status code are read as OTLP ints (what the api_v3 test payload
  uses) or as enum names (`SPAN_KIND_SERVER`, what protobuf JSON gives). Exception
  events are kept, because they tell timeouts from connection errors.
- The loader has its own span type (adds events and status message) instead of
  `jaeger.Span`, so `jaeger.py` on main is not touched.

### R-09 Metrics file format expected by the loader
- PLAN.md leaves the format to stage 2. Proposed: `metrics.json.gz` (or
  `metrics.json`) holding one Prometheus `/api/v1/query_range` response, or a JSON
  list of them, with raw counter values (no `rate()`), step = scrape interval.
  Exactly one `metrics.*` file per run.
- A series that is absent for some samples is read as stopped there (killed
  target, staleness marker). A counter that drops is a reset. A series first seen
  more than 1.5 scrapes after its job's first sample is read as starting from 0
  (prometheus_client creates a label child on first use).

### R-10 Topology description given to methods
- `rca/topology.py`: components, call edges (gateway calls redis, checker,
  mock_llm), Prometheus job per component, and the Toxiproxy listen ports that
  identify a client span's target (16379 redis, 18001 checker, 18002 mock_llm;
  `db.system = redis` also identifies redis). A test checks it against
  `deploy/toxiproxy.json`, `deploy/prometheus.yml` and the gateway settings.
- This is the "topology description" PLAN.md allows in stage 5. It carries no
  fault information. Without it, every client span has `server.address =
  toxiproxy` and the callee is only visible from the callee's own server span,
  which is missing exactly when the callee is down.

### R-11 What the app-only view keeps
- Series whose `job` label is gateway, checker or mock_llm, except `up` and
  `scrape_*`. This keeps the services' own process metrics
  (`process_cpu_seconds_total`, `process_resident_memory_bytes`): they come from
  the services' `/metrics`, so they are application data. The methods on this
  branch do not use them.
- Both views drop `prompt_id` and `prompt_label` from the loadgen log (D-072).
  `manifest.json` is in neither view.

### R-12 Views are cut at incident time + 120 s by default
- `load_view` cuts at incident + 120 s unless told otherwise, the longest
  evidence window in PLAN.md. The fault lasts 120 s, so the recovery period is
  never shown to a method. `View.cut` gives the 15, 30 and 60 s cuts.
- "Observable by the cut" means: spans that ended, metric and docker and vmstat
  samples taken, and loadgen requests whose response came back (send time +
  latency) by then.

### R-13 Container names
- docker stats rows are matched to components by compose service name, with or
  without the `<project>-` prefix and `-<n>` suffix (`blastradius-checker-1`).
  The docker_stats.csv columns expected: `ts, container, cpu_pct, mem_bytes,
  mem_limit_bytes` (CPU percent of one core, as `docker stats` prints it).
  `host_vmstat.csv`: `ts` plus the vmstat column names; `st` is steal.

### R-14 Synthetic recordings
- `rca/synthetic.py` simulates the toy system per request (Poisson arrivals,
  lognormal latencies, the F3 token bucket and gateway retries in time order) and
  writes every file in the layout, using the real loadgen writer, the real ground
  truth record and the injector's fault catalog.
- Fault effects follow the FAULTS.md expected symptoms, which are pre-run
  hypotheses. Tests on synthetic data check the code, not accuracy on the real
  system. Span names and attributes match the instrumented gateway (old HTTP
  semantic conventions: `http.url`, `http.status_code`); a test runs the real
  gateway with OTel instrumentation and parses its spans.
- Effects start 0.05 s after inject issue, so slightly before the confirm time
  (the incident time), as expected on the real system.
- Not modelled: in-flight gauge, host steal correlated with load, Jaeger loss,
  clock effects, checker queueing beyond a lognormal.

### R-15 Shared feature layer
- Both methods read the same per-component features over a time window
  (`rca/features.py`): from traces, served and called rates, served/called ratio,
  connection error, timeout, 5xx and 429 shares, median latency, median exclusive
  time, shares of categorical span attribute values; from metrics, series
  presence, `up`, request rate, 5xx and 429 shares, mean latency from the
  histogram, shares of single-label counter values (checker verdicts); from docker
  stats, container presence, mean CPU, max memory / limit.
- The gateway's callers are the loadgen requests, so its called rate and failures
  come from the loadgen log.
- Exclusive time of a server span = its duration minus the union of the client
  spans the same service made in the same trace. Backoff waits between mock_llm
  attempts count as gateway time, as FAULTS.md F3 expects.

### R-16 Minimum events per feature
- A share, percentile or mean needs at least `min_events = 5` events in the
  window or bin, otherwise the feature is left out. Default, not tuned.

### R-17 Client call outcomes
- ok, throttled (429), http_5xx, http_4xx from the HTTP status; without a status,
  an error span is a timeout if an exception type or the status message contains
  "timeout", otherwise a connection error.
