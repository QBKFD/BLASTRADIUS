# Decisions on branch rca-methods

Decisions made on the `rca-methods` branch (stage 3 groundwork: LLM budget guard,
recording loader, rule baseline, statistical method). They are renumbered into
DECISIONS.md when the branch merges. Same conventions as DECISIONS.md: date, before
or after results, source (owner or proposed).

All entries: 2026-11-28, before results, proposed. No recording from the real
system was read on this branch; every test uses synthetic recordings. No threshold
below was fitted to data; each is a named parameter with a default, to be tuned on
dev runs only.

Owner review, 2026-11-29 (before results): R-01 to R-25 accepted as proposed,
with the notes on R-02, R-18 and R-21 below.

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
  overstated (stricter cap).
- **Accepted** (owner review 2026-11-29): 1.0 is kept on purpose. It overstates
  EUR cost, which is the safe direction for a hard cap.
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
- **Amended by R-26** (RECORDING_FORMAT.md).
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
- **Amended by R-26** (RECORDING_FORMAT.md).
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
- **Amended by R-26** (RECORDING_FORMAT.md).
- Series whose `job` label is gateway, checker or mock_llm, except `up` and
  `scrape_*`. This keeps the services' own process metrics
  (`process_cpu_seconds_total`, `process_resident_memory_bytes`): they come from
  the services' `/metrics`, so they are application data. The methods on this
  branch do not use them.
- Both views drop `prompt_id` and `prompt_label` from the loadgen log (D-072).
  `manifest.json` is in neither view.

### R-12 Views are cut at incident time + 120 s by default
- **Amended by R-26** (RECORDING_FORMAT.md).
- `load_view` cuts at incident + 120 s unless told otherwise, the longest
  evidence window in PLAN.md. The fault lasts 120 s, so the recovery period is
  never shown to a method. `View.cut` gives the 15, 30 and 60 s cuts.
- "Observable by the cut" means: spans that ended, metric and docker and vmstat
  samples taken, and loadgen requests whose response came back (send time +
  latency) by then.

### R-13 Container names
- **Amended by R-26** (RECORDING_FORMAT.md).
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

## RCA methods

### R-18 Rule baseline structure and default thresholds
- Callees (redis, checker, mock_llm) are checked first; the gateway is blamed only
  if no callee rule fires. Per component, in priority order: unavailable,
  rate_limited, error_responses, misconfiguration (only if no earlier rule fired),
  latency, resource only. Fired rules are ranked by priority, then strength. If
  nothing fires, the answer is "none". The list is not padded with guesses, so
  top-3 often equals top-1 for this method.
- **Accepted** (owner review 2026-11-29): top-3 stays unpadded. README note
  (stage 6): the rule baseline's top-3 accuracy is close to its top-1 because it
  lists only the rules that fired; it is not a ranking over all candidates.
- Defaults (`RuleParams`), none fitted: share rise 0.3 for connection errors, 5xx
  and categorical shifts; 429 rise 0.1; "serves almost none" = served/called at
  most 0.2; series or container gone = presence at most 0.2 after at least 0.8 in
  the baseline; `up` at most 0.5; latency ratio 2.0; CPU ratio 2.0 and at least 50%
  of one core; memory at least 0.9 of the limit.
- `network_loss` has no rule (no initial fault and no clear symptom to write a
  rule from). The statistical method cannot output it either.

### R-19 Baseline window
- Both methods compare against [incident - 105 s, incident - 5 s), clipped at the
  start of the recording. 100 s fits inside the 120 s minimum baseline phase, so
  the 30 s settle is never used. The 5 s gap is there because a fault can act
  between inject issue and confirm, before the incident time (for example
  `docker compose stop` returns after the container has exited). Both are
  parameters.

### R-20 Statistical method: bins, z-scores, threshold
- 10 s bins; a last bin shorter than 5 s is dropped, so the 15 s cut has one
  incident bin. z = direction x (mean of incident bins - mean of baseline bins) /
  max(sd of baseline bins, floor). Floors: 0.02 for shares, max(1 ms, 5% of the
  baseline mean) for times, max(1 point, 5%) for CPU percent. At least 3 baseline
  bins. Anomalous at z >= 3. All defaults, not fitted.
- On synthetic data (6 extra seeds, all cuts) one control run got a false alarm at
  the 15 s cut (checker verdict share, few events per bin). Left as is: the floor
  and threshold are tuned on dev runs, not on synthetic data.

### R-21 Latency without resource evidence is typed added_latency
- Both methods type a latency rise as cpu_saturation (or memory_saturation) only
  when container data shows that resource saturated. Without container data (the
  app-only view) the type is added_latency.
- Consequence: for F4 in the app-only view both methods name the right component
  with the wrong fault type, by construction. The alternative, defaulting to
  cpu_saturation because that is the only latency fault in the catalog, uses
  catalog knowledge the methods are not supposed to have.
- **Accepted** (owner review 2026-11-29). The F4 app-only test expects
  (checker, added_latency).

### R-22 Statistical method: what is scored and how candidates are ordered
- Scored: served/called ratio, connection error, timeout, 5xx and 429 shares,
  latency and exclusive time, categorical shares (two-sided), metric presence and
  `up`, container presence, CPU, memory. Not scored: request rates, because a
  callee's rate is set by its caller (traffic to checker and mock_llm falls in F2,
  traffic to mock_llm falls in F5 and F6).
- Order: anomalous components without an anomalous callee, then other anomalous
  components, each by score, each with its anomalous fault types by z; then
  "none"; then the remaining components with their best type.

### R-23 Categorical output shifts
- A shift in the share of any low-cardinality string or bool span attribute value
  (at most 10 values in the view), or of a single-label counter's label value,
  is read as misconfiguration. Not specific to the checker: on this system it picks
  up `checker.verdict` and `checker_verdicts_total`, and also `gateway.decision`.
- The rules accept a shift only when no error rule fired. The statistical method
  does not; it often lists (gateway, misconfiguration) below the root cause,
  because `gateway.decision` moves with every fault.

### R-24 Host steal not used by the methods
- `host_vmstat.csv` is loaded in the full view but neither method reads it. Steal
  is a host property, not a candidate component; it is for the sensitivity
  analysis.

### R-25 Method interface
- `diagnose(view, incident_time, params=None) -> Diagnosis`: pure functions, no
  I/O, same output for the same input. `Diagnosis` has ranked, unique
  `Candidate(component, fault_type)` pairs and a free-form evidence dict that is
  not scored. Compute time, tokens and cost (PLAN.md interface) are measured by the
  stage 3 runner around the call, not inside it.

## Night run, 2026-11-29

All entries below: 2026-11-29, before results. Source noted per entry.

### R-26 Recording format fixed (RECORDING_FORMAT.md)
- Owner (the nine rules); proposed (details). Amends R-08, R-09, R-11, R-12, R-13.
- Metrics: raw samples from instant queries with a range selector
  (`{__name__=~".+"}[300s]`), not `query_range`, stored as a JSON list of the
  responses in `metrics.json.gz`. A stopped series is a gap, never a value
  carried forward by the lookback.
- Traces: one trace per line; the recorder pages through Jaeger and writes
  `trace_completeness` (traces with a gateway server span / loadgen rows that were
  sent) to the manifest; below 0.99 the run gets the flag
  `trace_completeness_below_0.99`. A flag does not exclude the run (D-024).
- `incident.json` is `{"incident_time": "<ISO Z>"}`.
- `docker_stats.csv`: `ts, container, state, cpu_pct, mem_bytes, mem_limit_bytes`,
  one row per container per sample, stopped containers with their state and empty
  usage; CPU in percent of one core. A container counts as present only when its
  state is `running`.
- vmstat as CSV with named columns. Every CSV and manifest timestamp is unix float
  seconds; `incident.json` and `ground_truth.json` keep ISO Z.
- Cuts by span end. A loadgen row is visible at send time + latency, a timeout at
  send time + `loadgen_timeout_s` (manifest, default 15 s), an overflow at its
  planned time.
- The topology description goes to every method, the LLM included; added to
  PLAN.md ("RCA task definition").
- The recording includes the settle phase; `phases.settle_end` in the manifest
  marks its end. The view carries `settle_end`, and both methods clip their
  baseline at it.
- Consequence for R-11: the loader now reads two manifest fields
  (`phases.settle_end`, `loadgen_timeout_s`) and nothing else from it. The manifest
  must not hold any fault field; a test checks the synthetic one.
- The loader still tolerates the R-08 variants (bare `resourceSpans` lines, enum
  names, duplicate spans) and a single metrics response instead of a list.

### R-27 Scorer definitions
- Proposed (follows PLAN.md "Planned metrics" and D-052).
- Per run: top-1 and top-3 component use the distinct components in rank order
  (`Diagnosis.components()`); top-1 and top-3 pair use the candidate list as
  ranked. A control's truth is (none, none).
- The four accuracies are computed over fault runs only. Controls get two numbers:
  share with top-1 "none" and the false alarm rate (top-1 not "none"), both with
  Wilson CIs.
- Per-fault tables (all four metrics in `results`, top-1 component in the
  markdown) for both views; descriptive.
- Primary comparison: full view, fault runs pooled, top-1 component, exact
  two-sided McNemar of each family method against the rule baseline, Holm at
  alpha 0.05, and a paired bootstrap 95% percentile CI of the accuracy difference
  (10,000 resamples, seed 0 by default).
- Family default: every scored method except the baseline and `random`; the
  frozen list is passed explicitly at the freeze.
- Random-guess baselines printed as in PLAN.md: 0.20, 0.60, 1/33, 3/33.
- Not built yet: evidence-window table (accuracy per cut), time to diagnosis per
  run, LLM cost tables, steal sensitivity analysis. `diagnose_runs` already takes
  `cut_s` and records compute time per diagnosis (median and p95 reported).

### R-28 Failures, exclusions and missing diagnoses
- Proposed.
- A method that raises on a run gets a wrong diagnosis on every metric; the error
  is kept and failures are counted per method and view (same rule as D-061 for
  LLM answers).
- Runs with `injection_verified` false are dropped before scoring and listed.
- A family method or the baseline missing any fault run in the full view stops the
  evaluation with an error instead of testing on fewer runs (PLAN.md: the family is
  methods scored on all fault runs). Two diagnoses for the same run, method and
  view are an error.

### R-29 Seeded random baseline
- Proposed (PLAN.md stage 3 lists it).
- Shuffles the five candidate components (including "none") and gives each a
  uniformly random fault type out of the eight; seeded by a seed and the incident
  time only. Expected top-1 and top-3 component accuracy 0.20 and 0.60. Its
  expected pair top-1 accuracy on a fault run is 1/5 x 1/8 = 1/40, not the 1/33
  PLAN.md prints (uniform over 33 pairs). The printed 1/33 and 3/33 stay as the
  reference lines. Not in the primary family.

### R-30 LLM evidence summary content
- Proposed.
- `rca/llm_method.py` builds one plain-text summary per run and view: a header
  with the windows (times relative to the incident), the topology description
  (`topology.describe()`, the same facts the other methods get), a legend of
  feature names, then per component every feature from `rca/features.py` as
  "baseline -> incident", the loadgen status mix, failed client calls in the
  incident window grouped by caller, callee and exception type, and a timeline of
  five features in 30 s bins.
- Values only, no z-scores and no rule verdicts, so the LLM is not a copy of the
  other methods. Same baseline window as the other methods (R-19), clipped at the
  settle end (R-26).
- `served_rate` is left out for a component with no server spans in the whole
  view (redis), where a 0 would mislead.
- The topology text states the call order (redis, then checker, then mock_llm only
  if the checker allows the request). That is from PLAN.md's system description,
  not the fault catalog.

### R-31 Evidence budget and token estimate
- Proposed. Owner set the 20k default.
- `SummaryParams.token_budget = 20_000` applies to the summary. The size is
  estimated locally as characters / 3.0 (`chars_per_token`), with no API call;
  numeric text often runs above 1 token per 4 characters, so 3.0 is the cautious
  side. The guard still counts exactly before each call and refuses 100k or more.
- Over budget: drop the timeline, then the error list, then the loadgen mix; if the
  per-component section alone is still too long, cut it at the budget and add a
  visible marker. The summary reports what was dropped.
- Synthetic runs give about 1,600 to 1,800 estimated tokens, under PLAN.md's 8k
  target; real runs will be measured at the pre-freeze measurement (D-064).

### R-32 Answer schema and strict parser
- Proposed.
- Structured output (`output_config.format`, `json_schema`): an object with only
  `candidates`, a list of objects with only `component` and `fault_type`, both
  enums from the FAULTS.md vocabulary. No free-text rationale, to keep output
  tokens down.
- The schema has no array length limits: the structured-output docs list complex
  array constraints as unsupported. The parser enforces 1 to 5 candidates.
- The parser fails on: stop reason `max_tokens` or `refusal`, no text, not JSON,
  any extra or missing key, non-string values, a label outside the vocabulary,
  "none" paired with anything but "none", duplicates. A failure counts as a wrong
  diagnosis and is not re-run (D-061); `make_method` raises `LLMAnswerError`, which
  the scorer records as a failed diagnosis (R-28).

### R-33 Prompt and request
- Proposed.
- Fixed system prompt: the task (localisation, the incident started at time 0),
  the label vocabulary, "none" handling, one sentence that symptoms can come from
  a called component or an earlier step of the request, and "answer only with the
  JSON object". No fault catalog, no examples. `prompt_sha256()` hashes the system
  prompt, schema and legend for the freeze entry.
- Request: model `claude-haiku-5-5` for development, `max_tokens` 8000,
  `output_config.effort = "low"`, no `thinking`, `temperature` or other sampling
  fields (D-061). Every call goes through `BudgetGuard.call` with a purpose string
  `<prefix>:<view>:<incident time>`.
- Only the standard Messages API path exists. The batch path (D-060, D-062) is not
  built yet.
- `LLMResponse` gained a `text` field (joined text blocks); `AnthropicBackend`
  fills it. Amends R-06.
