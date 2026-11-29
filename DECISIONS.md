# Decisions

Every design choice, when it was made, and whether it was made before or after seeing
any results. "Results" means any measurement from the system: baseline noise, dev
runs, test runs or RCA scores.

Source:
- **owner**: set in the project brief.
- **proposed**: chosen while writing the plan; needs owner review.

Owner review on 2026-11-25 (before results): every proposed decision D-001 to D-043 is
accepted, except those marked **superseded** or **amended** below; the changes are
D-044 to D-059. Superseded entries stay in the log unchanged apart from that mark.
Later entries marked **proposed** still need review. Owner review 2 (D-060 to D-065)
and owner review 3 (see that section) are also before results.

## Infrastructure

### D-001 Docker Compose only
- 2026-11-25, before results, owner.
- No Kubernetes. One compose file per system under test.

### D-002 Single host, load generator on the same host
- 2026-11-25, before results, owner.
- netcup VPS Lite 2 G12.5s. The load generator competes with the system for CPU.
  Mitigation: `cpus` caps per container (D-034), CPU steal and baseline variance
  measured and reported (D-028).

### D-003 No Grafana
- 2026-11-25, before results, owner.
- Data is read through the Prometheus and Jaeger APIs. UIs only for manual inspection.

### D-004 All ports on 127.0.0.1
- 2026-11-25, before results, owner.
- UIs over SSH tunnel. Checked with `ss -tlnp` in the stage 1 done test.

### D-005 Python 3.12, uv, FastAPI, pytest, ruff, gitleaks
- 2026-11-25, before results, owner.
- `.python-version` pins 3.12. `requires-python = ">=3.12,<3.13"`.

### D-006 Build backend hatchling, src layout, no runtime dependencies yet
- 2026-11-25, before results, proposed.
- Dependencies are added in the stage that needs them. pytest uses `pythonpath = src`
  so tests run without an editable install.

### D-007 Pre-commit hook as a plain git hook
- 2026-11-25, before results, proposed.
- `.githooks/pre-commit` runs `gitleaks git --pre-commit --staged`. Enabled per clone
  with `git config core.hooksPath .githooks`. It refuses the commit if gitleaks is not
  installed.
- Alternative: the pre-commit framework. Not chosen because it needs an extra tool and
  its gitleaks hook builds gitleaks with Go. Can switch later if ruff should also run
  on commit.

### D-008 Secrets only in `.env`
- 2026-11-25, before results, owner.
- `.env` and `.env.*` are git-ignored, except `.env.example` with empty values.

## System under test (stage 1)

### D-009 Topology is a chain: gateway -> checker -> mock_llm, gateway -> redis
- 2026-11-25, before results, proposed.
- **Superseded by D-044.**
- Read literally from the brief. The checker proxies allowed prompts to mock_llm.
- Alternative: gateway calls checker, then calls mock_llm itself (fan-out). Gives a
  different propagation pattern (LLM errors would not pass through the checker).

### D-010 Gateway fails closed on checker failure, with the same 403 as a policy block
- 2026-11-25, before results, proposed.
- **Superseded by D-045.**
- Connection error, timeout or 500 from the checker leads to 403 "blocked" with the
  same body as a policy block. The block reason is not a metric label. Gateway client
  spans to the checker carry the error. A 502 from the checker (upstream LLM error)
  is passed on as 502.
- This is what makes F5 misleading at the metric level and visible in traces.

### D-011 Gateway uses Redis for per-client rate-limit counters; Redis down gives 503
- 2026-11-25, before results, proposed.
- Redis client timeout 50 ms. No fallback (fail closed). No response cache, to keep
  Redis behaviour simple.

### D-012 Checker retries only 429 from mock_llm
- 2026-11-25, before results, proposed.
- **Superseded by D-046.**
- Up to 2 retries, exponential backoff with seeded jitter, Retry-After honoured up to
  1 s. 503 is not retried. Gives F3 its propagating behaviour and keeps F1 simple.

### D-013 Gateway timeout to checker 5 s
- 2026-11-25, before results, proposed.
- **Superseded by D-047.**
- Above the checker's worst-case retry time plus LLM latency, so F3 and F4 should not
  cause fail-closed blocks. Revisited after the capacity test (stage 1).

### D-014 Mock LLM implements a subset of the Anthropic Messages API
- 2026-11-25, before results, proposed.
- So that PROMPTWALL's Anthropic backend can point at it in stage 5 through a base URL
  setting, without a new backend. Needs a check that PROMPTWALL allows a base URL.

### D-015 Toxiproxy on all four edges, including loadgen -> gateway
- 2026-11-25, before results, proposed.
- **Amended by D-048** (edge list changes with the topology).
- No initial fault uses Toxiproxy. Kept in the path so later network faults need no
  topology change, and so baseline latency already includes the proxy hop.

### D-016 Metrics with prometheus_client, traces with the OTel SDK sent directly to Jaeger
- 2026-11-25, before results, proposed.
- No OTel collector, to save memory. Jaeger all-in-one receives OTLP.

### D-017 100% trace sampling
- 2026-11-25, before results, proposed.
- Load is low enough; RCA needs complete traces. Completeness checked per run.

### D-018 Prometheus scrape interval 5 s
- 2026-11-25, before results, proposed.
- 1 s gives finer data but adds CPU load on a shared host. Confirmed or changed after
  the baseline noise check, before any fault run.

### D-019 Jaeger in-memory storage with a trace cap; traces exported after each run
- 2026-11-25, before results, proposed.
- Trace completeness (at least 99% of loadgen requests) is checked per run.

### D-020 Admin and fault endpoints on separate ports, not traced, not in metrics
- 2026-11-25, before results, proposed.
- Prevents the injection call from appearing in the data given to RCA methods.

### D-021 No Redis exporter
- 2026-11-25, before results, proposed.
- Redis is visible through gateway client spans and `docker stats`. Saves a container.

### D-022 Load generator is open loop
- 2026-11-25, before results, proposed.
- Poisson arrivals at a fixed rate with a fixed seed, so slow responses do not reduce
  offered load (no coordinated omission). Rate set to 30 to 40% of the measured
  saturation rate in stage 1, fixed before any fault run. Fixed prompt set with about
  5% malicious prompts.

## Faults

### D-023 Initial fault catalog: 6 faults, two per difficulty level
- 2026-11-25, before results, owner (fault list); proposed (injection methods).
- See FAULTS.md.

### D-024 Ground truth from the injector only
- 2026-11-25, before results, owner.
- A run is excluded only if the injector's own verification fails. Never on symptoms
  or RCA output. Excluded runs are repeated, counted and reported.

### D-025 Redis down and checker crash use docker stop and docker kill, not Toxiproxy
- 2026-11-25, before results, proposed.
- A real outage of the component, so the ground truth component is the one that
  failed. Toxiproxy would model a network partition instead.

### D-026 CPU pressure through stress-ng inside the checker container
- 2026-11-25, before results, proposed.
- Limited by the checker's `cpus: 1.0` cap, so it does not load the whole host.
  stress-ng is in the checker image only for this purpose. The checker does a fixed
  amount of CPU work per request so the pressure has an effect.

### D-027 No config change signal given to RCA methods
- 2026-11-25, before results, proposed.
- The checker logs reloads but exposes no config version metric, and no deploy log is
  part of the RCA view. Keeps F6 silent. A later condition with a change log is
  possible.

## Experiment protocol

### D-028 CPU steal measured per run; sensitivity analysis on high-steal runs
- 2026-11-25, before results, owner (measure steal); proposed (analysis).
- `vmstat 1` on the host for every run. Threshold for exclusion in the sensitivity
  analysis set from the stage 1 baseline (for example the p95 of 1-min mean steal),
  before any fault run.

### D-029 Run timing
- 2026-11-25, before results, proposed.
- Settle 30 s, baseline 120 s plus seeded 0 to 30 s, fault 120 s, recovery 60 s,
  export after 10 s. About 6 min per run.

### D-030 Seeded random run order, faults and controls interleaved
- 2026-11-25, before results, proposed.
- Spreads time-of-day and neighbour noise evenly over fault types.

### D-031 Run counts: dev 3 per fault plus 3 controls; test 20 per fault plus 20 controls
- 2026-11-25, before results, proposed.
- Test set about 14 h. Wilson CI half-width about 0.17 to 0.2 per fault type, about
  0.07 to 0.09 pooled.

### D-032 Opaque random run IDs
- 2026-11-25, before results, proposed.
- Directory names carry no fault information.

### D-033 Paired design
- 2026-11-25, before results, owner.
- Record once, score every method on the same recordings.

### D-034 Memory and CPU caps per container
- 2026-11-25, before results, owner (mem_limit, under about 3 GB); proposed (values).
- Planned values in PLAN.md, total 2496 MB. Revised after `docker stats` in stage 1.

## RCA task and evaluation

### D-035 Incident time given to methods is the true fault start
- 2026-11-25, before results, proposed.
- **Amended by D-049** (scope statement).
- The benchmark measures localization given detection. Control runs get a placebo
  incident time from the same distribution.
- Alternative: methods detect the incident themselves. Harder to score and mixes
  detection with localization.

### D-036 Methods are not given the fault catalog
- 2026-11-25, before results, proposed.
- Output uses a general vocabulary (FAULTS.md) that includes types never injected.

### D-037 Candidate set includes "none"
- 2026-11-25, before results, proposed.
- Allows false alarm measurement on control runs.

### D-038 Primary metric: top-1 component accuracy
- 2026-11-25, before results, proposed.
- **Superseded by D-051.**
- Top-3 component accuracy is reported as requested, but with 5 candidates chance is
  0.60, so it says little. Pair (component, fault type) accuracy is also reported.
  Chance levels printed next to every result.

### D-039 Statistics
- 2026-11-25, before results, owner (95% CIs, Wilson or bootstrap); proposed (details).
- **Superseded in part by D-052** (pairwise all-method tests dropped).
- Wilson for single proportions. McNemar exact for paired top-1 comparisons with Holm
  correction. Paired bootstrap (10,000 resamples, fixed seed) for differences and for
  non-proportion aggregates.

### D-040 Time to diagnosis = evidence window plus compute time
- 2026-11-25, before results, proposed.
- Recordings cut at incident time + 15, 30, 60, 120 s.

### D-041 LLM diagnoses run 3 times; sample 1 is scored
- 2026-11-25, before results, proposed.
- **Superseded by D-056** (itself amended by D-063).
- Samples 2 and 3 only for agreement rates.

### D-042 Dev/test split and freeze
- 2026-11-25, before results, proposed.
- Tuning on dev runs only. Test set recorded after method code SHA, prompt hash, model
  ID and thresholds are logged here.

### D-043 RCA view includes Prometheus `up` and `docker stats`
- 2026-11-25, before results, proposed.
- **Superseded by D-050.**
- Realistic monitoring data, but it makes F2 and F5 easier (missing container, `up` =
  0). Option to also score an "application-only" view (traces and service metrics
  only) on the same recordings; open question.

## Owner review, 2026-11-25

All entries below: 2026-11-25, before results.

### D-044 Topology: the gateway orchestrates
- Owner. Supersedes D-009.
- gateway -> redis (rate-limit counter), gateway -> checker (verdict), then
  gateway -> mock_llm. The checker makes no outgoing calls. Matches PROMPTWALL, where
  the proxy runs its checks and then calls the LLM.

### D-045 Gateway failure handling in the new topology
- Proposed (follows from D-044). Supersedes D-010.
- Checker connection error, timeout or 500: 403 "blocked", same body as a policy
  block; reason not a metric label; the checker client span carries the error.
- Any mock_llm failure (after retries for 429): 502 to the client.

### D-046 The gateway retries 429 from mock_llm
- Proposed (follows from D-044). Supersedes D-012.
- Same policy as before, moved from checker to gateway: up to 2 retries, exponential
  backoff with seeded jitter, Retry-After honoured up to 1 s; 503 not retried.
- Differs from PROMPTWALL, which disables SDK retries; noted for stage 5.

### D-047 Gateway timeouts
- Proposed. Supersedes D-013.
- Checker 1 s (the checker only classifies). mock_llm 5 s per attempt. Revisited
  after the stage 1 capacity test, before any fault run.
- With 1 s, F4 may cause some fail-closed blocks in the tail; expected symptoms in
  FAULTS.md say so.

### D-048 Toxiproxy edges
- Proposed. Amends D-015.
- loadgen -> gateway, gateway -> redis, gateway -> checker, gateway -> mock_llm.

### D-049 Scope statement: localisation, not detection
- Owner. Amends D-035.
- PLAN.md states it now; the README states it with the results (stage 6 done test).

### D-050 Two RCA views scored on the same recordings
- Owner (both views); proposed (which is primary). Supersedes D-043.
- full: everything including Prometheus `up`, docker stats, vmstat. app-only:
  traces, service metrics, loadgen requests. Definitions in PLAN.md.
- The full view is used for the primary comparison; app-only is descriptive.
- **Confirmed by D-065.**

### D-051 Metrics
- Owner. Supersedes D-038.
- Primary: top-1 component accuracy. Secondary: top-1 and top-3 on the (component,
  fault type) pair. Top-3 component accuracy only in a secondary table next to its
  random-guess baseline.

### D-052 Preregistered primary comparison
- Owner. Supersedes D-039 in part.
- McNemar exact test, each method vs the rule baseline, top-1 component correctness,
  pooled over all 120 test fault runs, full view. Holm correction over the methods in
  the family. Per-fault results are descriptive only. Details in PLAN.md.
- Kept from D-039: Wilson CIs for single proportions; paired bootstrap CI for the
  accuracy difference, reported as effect size.
- Proposed detail: family = every method scored on all 120 fault runs, fixed at
  freeze; a method run only on a subset is descriptive.

### D-053 LLM models
- Owner.
- Development: Claude Haiku 5.5 only. Frozen test set: Claude Haiku 5.5 and Claude
  Opus 5.5; optional Qwen3.8 Max through an OpenAI-compatible backend.

### D-054 Hard LLM budget cap EUR 3 for the whole project, enforced in code
- Owner (cap); proposed (mechanism).
- Committed append-only ledger `llm_spend/ledger.jsonl`; calls refused if it is
  missing. Worst-case cost reserved before each call; refused if spent + reserved
  would exceed EUR 3. Prices and USD to EUR rate (with 10% margin) in a dated config
  file. SDK automatic retries disabled.

### D-055 Every LLM prompt under 100k tokens
- Owner.
- Input tokens counted before each call; 100k or more is refused. Also keeps Haiku 5.5
  in its lower price band (its price is higher above 100k tokens).

### D-056 LLM budget allocation
- Proposed; accepted with changes in D-063. Supersedes D-041.
- Estimate (list prices read 2026-11-25, 8k input and 1.5k output tokens per call):
  Opus 5.5 on all 140 runs x 2 views is about USD 17, far over the cap.
- Proposal: Haiku 5.5 on all test runs, both views, sample 1. Opus 5.5 on a seeded
  stratified subset of 30 runs (4 per fault, 6 controls), full view, sample 1. Haiku
  agreement samples and evidence-window cuts only on that subset. Qwen3.8 Max only
  if the remaining budget covers the subset. Estimated total about EUR 2.90.
- Consequence: Opus 5.5 is not in the primary test family (D-052).
- Estimates are replaced by measured tokens from dev runs before the freeze.

### D-057 Python 3.12 from uv; lock file committed
- Owner (uv installs Python); proposed (commit `uv.lock`).
- Python is installed by uv into its own directory, not system-wide.

### D-058 PROMPTWALL changes in stage 5 only, on a branch
- Owner.
- Instrumentation and any base URL setting go on a branch of the PROMPTWALL repo,
  merged only if its test suite passes. Nothing changes there before stage 5.

### D-059 Test set size confirmed
- Owner. Confirms D-031.
- 20 runs per fault plus 20 controls.

## Owner review 2, 2026-11-25

All entries below: 2026-11-25, before results.

### D-060 All test-set LLM calls to Anthropic use the Message Batches API
- **Accepted** (owner review 3).
- Owner.
- 50% discount on all tokens. Dev prompt development uses the normal Messages API.
  A batch request that errors or expires for infrastructure reasons is resubmitted
  once; that is not a re-run of a model answer. Batch requests cannot set `fallbacks`
  or `stream`; neither is used.

### D-061 LLM request settings: effort low, max_tokens 8000
- **Accepted** (owner review 3); README limitation added by D-084.
- Owner (set an explicit limit); proposed (values).
- What the API offers (checked 2026-11-25 against the Claude API reference): on
  Opus 5.5 thinking is always on; `thinking: {type: "disabled"}` and a thinking token
  budget (`budget_tokens`) are both rejected with a 400. The control is
  `output_config.effort` (`low`, `medium`, `high`, `xhigh`, `max`; default `medium`).
  `max_tokens` is a hard ceiling on thinking plus answer. Task budgets (beta) are
  advisory, meant for agent loops, minimum 20,000 tokens; not useful here.
- Set: `output_config.effort = "low"` and `max_tokens = 8000` for Opus 5.5 and Haiku
  5.5 (Haiku 5.5 also defaults to `medium`). Same settings for both, so the models
  differ only in the model. Results therefore describe effort low.
- `max_tokens` is revisited after the pre-freeze measurement (D-064).
- A response ending in `max_tokens` or `refusal`, or not parsing, counts as an
  incorrect diagnosis, is not re-run, and is counted per model.

### D-062 Batch chunks sized to the remaining budget
- **Accepted** (owner review 3).
- Proposed (follows from D-054 and D-060).
- A batch is submitted in chunks whose summed worst-case reservation fits in the
  remaining budget; reservations are replaced by actual cost when a chunk returns.
  Without this, reserving all 60 Opus calls at `max_tokens` would exceed the cap.

### D-063 Opus 5.5 subset: 60 runs
- **Accepted** (owner review 3).
- Owner. Amends D-056.
- Seeded, stratified: 8 runs per fault plus 12 controls, drawn and logged before the
  freeze. Opus 5.5 stays descriptive, not in the primary test family. Haiku 5.5
  agreement samples and evidence-window cuts use the same 60 runs. Estimated total
  with batch prices: EUR 2.70 plus EUR 0.30 reserve (PLAN.md).

### D-064 Pre-freeze cost measurement; stop if the cap breaks
- **Accepted** (owner review 3).
- Owner.
- 5 dev calls per test-set model, final prompt and settings, same API path as the
  test set. Input, output and thinking tokens (`usage.output_tokens_details`
  where the response has it), stop reason and cost recorded. The allocation is
  recomputed from measured values. If it exceeds EUR 3, work stops and the owner is
  told; the subset, effort, `max_tokens` and prompt are not changed to make it fit.

### D-065 Full view primary, app-only descriptive
- **Accepted** (owner review 3).
- Owner. Confirms D-050.

## Stage 1 design (proposed)

All entries below: 2026-11-25, before results, proposed. Details in STAGE1.md.
Entries marked **accepted** were accepted in owner review 3; the rest still need
review.

### D-066 One package, one image for all Python services
- **Provisionally accepted** (owner review 4); final confirmation pending.
- gateway, checker, mock_llm and loadgen share one image; the command selects the
  service. Less build time and disk; one lock file.

### D-067 stress-ng in the shared image
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Needed in the checker for F4. Present in all Python containers, unused elsewhere.

### D-068 Admin endpoints as a second uninstrumented server in the same process
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Separate port, not traced, not in metrics, not routed through Toxiproxy.

### D-069 Prometheus metrics are server-side only, plus checker verdicts
- **Accepted** (owner review 4), with the corrected sentence below.
- No client-side metrics for outgoing calls. Redis, checker and LLM call errors and
  retries are visible only in spans. No metric reports the gateway's failed calls to
  the checker or Redis, or its retries to mock_llm; metrics show only effects (403
  and 503 counts, stopped series, traffic drops). This gives a clear split between
  metric-only and trace-based evidence.
- Consequence: in the app-only view, a metrics-only method cannot name Redis for F2
  (no Redis exporter, D-021; noted in FAULTS.md).

### D-070 Tracing setup
- **Provisionally accepted** (owner review 4); final confirmation pending.
- OpenTelemetry auto-instrumentation for FastAPI, httpx and redis; OTLP over HTTP to
  Jaeger; batch span processor with 1 s delay; manual attributes listed in STAGE1.md;
  no attribute names a fault.

### D-071 One uvicorn worker per service
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Simple CPU behaviour under the `cpus` caps. The capacity test shows whether it
  limits throughput at the chosen rate.

### D-072 Synthetic prompt set
- **Provisionally accepted** (owner review 4); final confirmation pending.
- About 2,000 prompts from templates with a fixed seed, about 5% malicious. No
  external dataset. `prompt_id` and `prompt_label` are removed from both RCA views.

### D-073 Checker scoring and CPU work
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Keyword weights plus a deterministic hash term in [0, 0.3); normal threshold 0.9;
  block-all threshold 0.0. CPU work as SHA-256 iterations, calibrated once on the
  server to about 5 ms, then fixed.

### D-074 mock_llm latency model
- **Accepted** (owner review 3).
- Lognormal, median 300 ms, sigma 0.5, seeded by (run seed, request id), so a
  request has the same latency on every run.

### D-075 Load generator details
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Open loop, 50 client ids, in-flight cap 500 (overflow counted), client timeout
  15 s, schedule lag recorded; p99 lag under 50 ms required at the chosen rate.

### D-076 Redis rate limit 1000 per client per minute
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Never triggers at the planned load; the baseline check confirms zero 429s.

### D-077 Published ports
- **Provisionally accepted** (owner review 4); final confirmation pending.
- 127.0.0.1 only: 18080 gateway entry, 16686 Jaeger, 9090 Prometheus, 8474
  Toxiproxy API, 19002 checker admin, 19003 mock_llm admin. Redis not published.

### D-078 Baseline noise check: 3 sessions
- **Accepted** (owner review 3).
- 3 sessions of 10 min at different times of day, to see between-session steal
  variation. One session is enough for the done test.

### D-079 Capacity test procedure
- **Accepted, amended by D-083** (owner review 3).
- Steps 5, 10, 20, 40, 80 requests per second, 60 s each. Saturation: gateway p95
  above twice the 5 rps value, 5xx above 1%, or loadgen p99 lag above 50 ms.

### D-080 Unit tests run on the Mac without Docker
- **Provisionally accepted** (owner review 4); final confirmation pending.
- **Amended by D-097** (respx replaced by `httpx.MockTransport`).
- FastAPI test client, fakeredis, respx. Integration tests only on the server.

### D-081 Image versions pinned by tag and digest
- **Provisionally accepted** (owner review 4); final confirmation pending.
- Recorded in each run manifest.

### D-082 Restart policy `no` for every container
- **Accepted** (owner review 3).
- A killed container stays down until the injector restarts it; an unplanned crash
  is visible instead of hidden by a restart.

## Owner review 3, 2026-11-25

All entries below: 2026-11-25, before results.

Accepted: D-060 to D-065, D-074, D-078, D-082; D-061 with D-084; D-079 with D-083.
D-069 not yet accepted (owner asked for the full text first). D-066 to D-068, D-070
to D-073, D-075 to D-077, D-080 and D-081 still need review.

### D-083 Experiment load rate: 50% of the measured saturation rate, rounded down
- Owner. Amends D-079 (replaces "30 to 40%" in STAGE1.md and PLAN.md).
- Saturation rate as defined in D-079 (lowest step that meets a saturation
  condition). Load rate = 50% of it, rounded down to a whole number of requests per
  second.
- The measured saturation rate, the step results and the chosen load rate are logged
  here as a new entry when the capacity test runs (stage 1, step 11). That entry is
  marked after results (capacity measurement); no RCA results exist at that point.

### D-084 README limitation: effort low
- Owner. Adds to D-061.
- The README limitations (stage 6) state that results describe Haiku 5.5 and Opus
  5.5 at `effort = "low"`, not each model's best configuration.

## Owner review 4, 2026-11-26

All entries below: 2026-11-26, before results.

D-069 accepted with the corrected sentence. D-066 to D-068, D-070 to D-073, D-075 to
D-077, D-080 and D-081 provisionally accepted; the owner confirms or changes them
after the Mac-side build (MORNING_REPORT.md).

## Stage 1 build, Mac side (proposed)

All entries below: 2026-11-26, before results, proposed. Made while writing the
code; listed for owner review in MORNING_REPORT.md.

### D-085 Checker CPU work runs on the event loop
- The `/classify` handler is async and does the SHA-256 work inline, so one checker
  process serves requests one at a time. CPU pressure (F4) then shows as queueing
  latency. A sync handler would run in a thread pool and spread the work across
  threads under the GIL, which is harder to reason about.

### D-086 FastAPI "receive" and "send" sub-spans left out
- They add two spans per request and carry no RCA evidence. Jaeger memory goes
  further (D-019).

### D-087 Gateway decision value "limited"
- `gateway.decision` is `allowed`, `blocked`, `error`, or `limited` (Redis counter
  over the limit, 429). `limited` is not expected at the planned load (D-076).

### D-088 Gateway fails closed on any non-200 checker answer
- Connection error, timeout, any non-200 status, or a body that does not parse: 403
  with the policy-block body. Extends D-045, which named 500 only.

### D-089 Redis client without retries; total 50 ms limit
- redis-py retries are off (one attempt per request). The INCR plus EXPIRE pipeline
  also runs under a 50 ms total limit, on top of the socket timeouts. Key TTL 120 s.

### D-090 mock_llm details
- Error mode: per-request decision from a hash of the request id, so a partial rate
  hits the same requests on every run.
- Rate limit mode: token bucket with one second of capacity (at least 1 token), full
  when the mode is set.
- Errors and 429 return at once, without the model latency (fail fast, FAULTS.md F1).
- Invalid requests: 400 in the Anthropic error shape. Output tokens = words in the
  answer; input tokens = characters / 4.

### D-091 Load generator details
- Request id = first 16 hex characters of SHA-256 over (seed, index). Status
  strings: HTTP code, `timeout`, `error:<type>`, `overflow`. Log written as CSV,
  gzip if the name ends in `.gz`.
- The loadgen container idles; a run is started with `docker compose exec`.
- `MOCK_LLM_LATENCY_SEED` is fixed at 0 in compose. Whether load and latency seeds
  change per run is decided in stage 2.

### D-092 Prompt set composition
- Exactly 100 of 2,000 prompts are malicious (5%), each with one policy phrase of
  weight 1.0. Under the normal policy the checker blocks exactly the malicious
  prompts (tested); the hash term never crosses the threshold on its own.

### D-093 Fault mechanics
- F4: `stress-ng --timeout` = fault duration + 30 s, so it cannot end before the
  revert; the revert stops it with `pkill`.
- F2: Redis PING via `docker exec redis redis-cli ping`, because Redis is not
  published on the host (D-077). Revert is confirmed only when PING works and
  gateway health is OK.
- F6: the injector writes a runtime copy of the policy in `runtime/checker/`
  (git-ignored); the checker mounts that directory, so the atomic rename is seen.

### D-094 Injector timeline on failure
- Hold time counts from confirmation. If injection is never confirmed within 10 s,
  the run is still held and reverted, `injection_verified` is false and
  `inject_confirmed_at` is null (the run is excluded, FAULTS.md). A revert not
  confirmed within 60 s raises an error with the record attached; the runner must
  stop, because the system is not clean.

### D-095 Capacity test details
- Latency measured at the load generator (through Toxiproxy), not from gateway spans.
  Timeouts, connection errors and overflow count as errors. Step i uses seed + i.
  If no step saturates, no load rate is set and the owner decides.

### D-096 Images and container details
- python 3.12.16-slim-trixie, uv 0.11.28, redis 8.12.0-alpine, toxiproxy 2.13.0,
  jaeger 2.23.0, prometheus v3.16.0; digests read from the public registries on
  2026-11-26 (D-081). The apt packages stress-ng and procps are not version-pinned.
- App containers run as a non-root user. Jaeger takes OTLP over HTTP only.
  Toxiproxy has no health check.

### D-097 Test tooling
- `httpx.MockTransport` instead of respx (one dependency fewer); amends D-080.
  Integration tests are deselected by default and run with `pytest -m integration`.

## Server bring-up fixes

All entries below: 2026-11-28, before results (no measurement taken). Fixes found on
the first `docker compose up --build` on the server.

### D-098 Runtime files prepared by scripts/setup-runtime.sh
- Owner (fix requested); proposed (details).
- Found: the checker exited with `FileNotFoundError: /etc/checker/policy.yaml`;
  `runtime/checker/` did not exist, so Docker created it empty and owned by root.
- Fix: `scripts/setup-runtime.sh` runs before `docker compose up`. It creates
  `runtime/checker/` owned by the current user, copies the default policy with an
  atomic rename, and is safe to re-run (resets the policy to the default). If the
  directory exists but belongs to another user, it stops and prints the `chown`
  command instead of using sudo.

### D-099 Jaeger queries use the api_v3 HTTP endpoints
- Owner (fix requested); proposed (details).
- Found: Jaeger 2.23 returns 404 for `/api/services` and `/api/traces`.
- Fix: `src/blastradius/jaeger.py` uses `/api/v3/services`, `/api/v3/traces` (with
  `query.service_name`, `query.start_time_min`, `query.start_time_max`,
  `query.num_traces`; both times required, RFC 3339) and `/api/v3/traces/{id}`.
  Responses are OTLP JSON. "No traces found" is a 404 and is read as an empty
  result. Paths checked against the running server. The smoke test uses this
  client; the stage 2 recorder will too.
- Seen while checking: the OTel SDK adds a random `service.instance.id` per
  process to the resource. It changes when a container restarts. Not acted on yet.

## Stage 1 server measurements, setup

All entries below: 2026-11-28, before results. No calibration, capacity or noise
number had been measured when they were written. One checker span (22.8 ms at
20,000 iterations) was seen while checking the span format; D-101 says how it was
used.

### D-100 service.instance.id in the RCA views
- Owner. Follows the note at the end of D-099.
- The OTel SDK puts a random `service.instance.id` on every span's resource; it
  changes when a container restarts.
- full view: kept. A restart is a real infrastructure signal, like `up` and
  `docker_stats.csv` in that view.
- app-only view: replaced by a constant per service, so a restart is not visible
  through it.
- Implemented in the stage 2 recorder and loader, with a test for each view.

### D-101 Checker calibration rule and candidate grid
- Owner (rule); proposed (grid, the second stop condition, tie rule, measurement
  path).
- STAGE1.md step 10 fixed only the target (about 5 ms), not the selection rule.
- Rule: for each candidate `cpu_iterations` value, recreate the checker with that
  value and confirm it through `GET /admin/config`; send 50 warm-up and then 300
  measured requests to `POST /classify`, one at a time; measure the server-side
  duration of the checker's `POST /classify` server span from Jaeger; choose the
  candidate whose median is closest to 5 ms. Tie: the smaller value.
- Stop without a choice if even the smallest candidate's median is above 5 ms
  (owner), or if the largest candidate's median is below 5 ms (proposed; no
  extrapolation past the grid).
- Grid: 500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 5000, 6000, 8000. Chosen
  from the earlier observation that 20,000 iterations gave 20 to 40 ms; if cost is
  roughly linear, 5 ms is near 2,500 to 5,000, so the steps are finer there.
- Requests go from the loadgen container straight to `checker:8001`, not through
  Toxiproxy; the server-side span does not include the proxy hop. No other load
  runs. CPU steal is recorded with `vmstat 1` and reported per candidate. The
  in-process `cpu_work` median is also recorded for reference and is not used for
  the choice.
- `CHECKER_CPU_ITERATIONS` in compose reads the environment so the sweep can set
  it; the chosen value becomes the compose default.

### D-102 Baseline collector
- Proposed. Implements the STAGE1.md baseline script as
  `src/blastradius/scripts/baseline.py`, with `src/blastradius/scripts/hostmon.py`
  for the host monitors.
- Runs on the host. One loadgen schedule of 660 s: 60 s warm-up (not scored), then
  600 s scored, split into ten 1-minute windows. Requests are assigned to windows
  by planned send time, spans by start time.
- Latency series from spans: gateway `POST /v1/chat` server span, checker
  `POST /classify` server span, mock_llm `POST /v1/messages` server span, and the
  gateway's Redis client spans (Redis has no spans of its own).
- docker stats: `docker stats --no-stream` in a loop, one sample about every 2 s
  (each call takes about 1 to 2 s, so the actual interval is 2 s or a little
  more). Memory is also read from cgroup v2 `memory.peak` (since container start,
  includes page cache) as a second figure.
- Traces exported from Jaeger in 10 s chunks by service gateway.
- Trace completeness matches loadgen request ids to a new gateway server span
  attribute `gateway.request_id`. The id is opaque (D-091). Whether the RCA views
  keep it is decided with the stage 2 loader.
- Redis failure rate = gateway 503 / scored requests. The gateway returns 503 only
  when the Redis step fails or times out.
- All three sessions use load seed 100, so the request schedule is the same and
  differences between sessions come from the host.
- Sessions 2 and 3 are started by transient systemd timers about 6 and 12 hours
  after session 1. Amended by the owner's night plan (2026-11-29): 05:00 and 11:00
  Europe/Warsaw (about 5.2 and 11.2 hours after session 1), each holding
  `flock ~/blastradius.lock` (waits up to 30 min). Sessions 2 and 3 run with
  toxiproxy at 128m (D-108).

### D-103 Redis timeout rule for the baseline check
- Owner (brief of 2026-11-28). The brief referred to this rule as already logged;
  it was not in this file, so it is logged here, before any baseline result.
- If more than 0.1% of scored requests in a baseline session fail at the Redis step
  (gateway 503), the gateway Redis timeout is raised from 50 ms to 200 ms and the
  session is run again.

### D-104 Server housekeeping
- Owner (security updates only); proposed (details).
- `unattended-upgrades` enabled through `/etc/apt/apt.conf.d/20auto-upgrades`.
  `52unattended-upgrades-security-only` clears the origin list of the Debian
  default (which also allows point-release updates) and allows only the two
  Debian-Security origins. Docker and other third-party repositories are not
  upgraded automatically.
- `Automatic-Reboot "false"`: with restart policy `no` (D-082) a reboot stops the
  stack.
- The apt timers (`apt-daily`, `apt-daily-upgrade`, once a day each with a random
  delay) can run during a measurement. Their next run times are noted with each
  session.
- uv 0.11.28 (same version as the Dockerfile) installed for the `deploy` user in
  `~/.local/bin`; STAGE1.md server setup lists it and it was missing. Needed for
  the smoke test and the host-side scripts.

### D-105 Host cleanup before measurements; loadgen output directory
- Owner (Caddy and root login); proposed (output directory).
- Found on 2026-11-28 during server housekeeping: a root console session between
  20:18 and 20:24 CET had set `PermitRootLogin yes` and installed a second app
  (Caddy on `*:80`, `/opt/coach-backend`, not running). The owner confirmed it was
  theirs and chose: stop and disable Caddy, set `PermitRootLogin no` in
  `/etc/ssh/sshd_config` and `/etc/ssh/sshd_config.d/10-hardening.conf` (backups
  kept with suffix `.bak-20261128`). coach-backend files stay. Afterwards
  `ss -tlnp` lists only sshd on 22 and the 127.0.0.1 Docker ports.
- `out/loadgen/` (the loadgen container's `/out`) had been created by Docker as
  root with mode 755, so the container (uid 10001) could not write to it.
  `scripts/setup-runtime.sh` now creates it with mode 1777 and refuses to run if
  `out/` belongs to another user.

## Stage 1 server measurements, results

Entries below are after results (calibration, capacity and noise measurements). No
RCA result exists at this point.

### D-106 Checker cpu_iterations = 4000
- 2026-11-28, after results (calibration), owner rule D-101 applied as written.
- Sweep run on the server at 22:35 UTC with no other load; output in
  `out/calibration/20261128T223556Z/` on the server (not committed).
- Server-side `POST /classify` span duration, 300 measured requests per candidate
  after 50 warm-up, all 350 answered 200:

  | cpu_iterations | median ms | p95 ms | max ms | in-process cpu_work median ms |
  |----------------|-----------|--------|--------|-------------------------------|
  | 500            | 1.067     | 1.783  | 3.824  | 0.411                         |
  | 1000           | 1.574     | 2.511  | 14.812 | 0.890                         |
  | 1500           | 2.162     | 3.214  | 13.400 | 1.407                         |
  | 2000           | 2.676     | 4.150  | 14.582 | 1.858                         |
  | 2500           | 3.285     | 5.572  | 14.787 | 2.262                         |
  | 3000           | 3.891     | 5.699  | 21.475 | 2.807                         |
  | 3500           | 4.210     | 5.810  | 21.419 | 3.634                         |
  | 4000           | 5.060     | 7.047  | 11.002 | 4.294                         |
  | 5000           | 5.825     | 8.010  | 18.203 | 4.752                         |
  | 6000           | 6.484     | 8.833  | 19.522 | 6.168                         |
  | 8000           | 9.668     | 14.345 | 61.266 | 7.979                         |

- Chosen: 4000 (median 5.060 ms, 0.060 ms from the target; next closest 5000 at
  0.825 ms and 3500 at 0.790 ms). Neither stop condition applied.
- CPU steal (`vmstat 1`) over the whole sweep: 163 samples, mean 0.037%, max 1%.
  Each candidate's request window lasted only 0.4 to 3.4 s (1 to 5 samples), all
  with steal 0.
- Server-side time is 0.4 to 1.7 ms above the in-process CPU work (FastAPI,
  validation, tracing). The medians are not exactly linear in the iteration count
  (for example 3500 to 4000 adds 0.85 ms, 4000 to 5000 adds 0.77 ms); the
  measurement noise is of that order.
- Compose default `CHECKER_CPU_ITERATIONS` set to 4000. With one request at a
  time (D-085) the checker ceiling is about 1000 / 5.06, so about 200 requests per
  second.

### D-107 Capacity result and experiment load rate: 40 requests per second
- 2026-11-28, after results (capacity measurement), owner rules D-079 and D-083
  applied as written. Fulfils the logging requirement of D-083.
- Run on the server at 22:40 UTC, checker at 4000 iterations, no other load;
  output in `out/capacity/20261128T224004Z/` on the server (not committed).
  Latency at the load generator, through Toxiproxy (D-095).

  | Step rps | Requests | p95 ms  | 5xx or unanswered | Unanswered | Lag p99 ms | Saturated by |
  |----------|----------|---------|-------------------|------------|------------|--------------|
  | 5        | 318      | 757.1   | 0.000             | 0          | 3.5        | none |
  | 10       | 578      | 674.9   | 0.000             | 0          | 2.3        | none |
  | 20       | 1226     | 668.7   | 0.000             | 0          | 3.6        | none |
  | 40       | 2358     | 714.0   | 0.0038 (9)        | 0          | 3.3        | none |
  | 80       | 4868     | 31999.1 | 0.518             | 2229       | 686.5      | p95, 5xx, lag |

- Saturation rate 80 rps (lowest saturated step); load rate = 50% rounded down =
  **40 requests per second**.
- The grid has no step between 40 and 80, so the true saturation point is
  somewhere above 40 and at most 80. The load rate is 50% of the step rate, but it
  is also the highest step that did not saturate, so the real headroom is unknown
  and may be small.
- The 9 errors at 40 rps are gateway 503s from the Redis step: the Redis client
  span took 57 to 103 ms (limit 50 ms), in two bursts of several requests at once,
  which points to stalls in the gateway process rather than slow Redis. 9 / 2358
  is above the 0.1% of D-103 for a baseline session.
- At 80 rps the gateway reached its CPU cap (docker stats max 101% of 1.0 CPU) and
  the load generator ran at its cap (mean 47% of 0.5 CPU, lag p99 686 ms). CPU
  steal was 0 in every step; host idle mean fell from 87.6% at 5 rps to 61.0% at
  80 rps.
- The 5 rps p95 (757 ms, 318 requests) is higher than at 10 and 20 rps; the
  doubling threshold (1514 ms) rests on that small step.
- Peak memory (cgroup `memory.peak`, since container start, includes page cache)
  against `mem_limit`: toxiproxy 61.8 of 64 MiB (96.5%), redis 48.0 of 128,
  gateway 80.8 of 256, checker 64.9 of 256, mock_llm 64.6 of 256, loadgen 58.8 of
  256, prometheus 126.5 of 512, jaeger 177.0 of 768. No container restarted or was
  OOM-killed. The toxiproxy figure is reported for the owner; its limit is not
  changed here (STAGE1.md step 13).

### D-108 Toxiproxy mem_limit 64m -> 128m
- 2026-11-29, after results (baseline session 1 memory). Proposed at 00:03 during
  the unattended night run; the owner asked for the same change at 00:05 (night
  plan), so the source is owner.
- Baseline session 1 (2026-11-28 22:47 UTC) ran with toxiproxy `mem_limit` 64m.
  Sessions 2 and 3 and every later run use 128m.
- Session 1 (40 rps): toxiproxy docker stats mean 56.5 MiB, peak 61.1 MiB; cgroup
  `memory.peak` 61.9 MiB of 64 MiB (96.7%). The capacity test showed the same peak
  at 80 rps. cgroup `memory.events` showed `max 0` and `oom_kill 0`, so the limit
  was never reached and did not cause reclaim during session 1.
- About 3% headroom leaves an OOM kill of an infrastructure container possible in
  fault runs, which would invalidate the run. Conservative option chosen: raise the
  limit to 128m before baseline sessions 2 and 3. Because the limit was never
  reached in session 1, raising it changes nothing that session 1 measured; it only
  removes the OOM risk. Total `mem_limit` 2560m, still under 3 GB.
- Alternative not taken: keep 64m until the owner decides. Rejected because an OOM
  kill during sessions 2 or 3 or a debug run would lose that run.
- Applied 2026-11-29 00:04 on the server: toxiproxy container recreated with
  128m. The gateway and loadgen containers were also restarted (not recreated) to
  drop pooled connections to the old proxy; the owner's instruction was to
  recreate toxiproxy only. Stack healthy afterwards, smoke test passed.

## Stage 2 code (proposed)

All entries below: 2026-11-29, before results (no fault run has been made),
proposed during the unattended night run (NIGHT_PLAN.md task 3).

### D-109 Per-run load generator seed
- **Accepted** (owner review 5: applies D-030, seeded schedule).
- Each run's load seed is the first 4 bytes of SHA-256 over
  ("load", schedule seed, run index). Order, load seeds and baseline jitter depend
  only on the schedule seed and the run counts; run IDs are random (D-032).

### D-110 F3 rate limit R = 11.4 requests per second
- **Accepted** (owner review 5: applies the FAULTS.md F3 rule). The same rule gives R at another load rate (R = 0.3 x 0.95 x rate).
- FAULTS.md F3: R is 30% of the normal mock_llm request rate. At the load rate of
  40 rps (D-107) and 5% blocked prompts (D-092), mock_llm gets about 38 rps, so
  R = 0.3 x 38 = 11.4 rps. Derived from the rule, not from a measured mock_llm
  rate; the debug runs show the measured rate and R stays until the owner reviews.

### D-111 Debug runs are kept apart
- **Accepted** (owner review 5: applies the night plan instruction).
- Debug runs are written to `recordings/debug/<run_id>/`, with `"label": "debug"`
  in the manifest, and are never used for tuning or results (NIGHT_PLAN task 4).
  The runner refuses `--label dev` and `--label test` until the owner reviews
  stage 2.

### D-112 Recorder follows RECORDING_FORMAT.md (rca-methods, R-26)
- **Waiting for the owner** (owner review 5): decides what the recordings hold, so what the methods can see (recording window, manifest extras). Kept as implemented for debug runs.
- Files, columns and timestamps as that file specifies. Traces: trace IDs listed
  per service over 10 s windows (split in half while a window returns the
  1,000-trace limit), each trace fetched once by ID, one per line. Metrics: instant
  queries with a range selector over consecutive windows of up to 300 s, raw
  samples, a list of responses.
- Recording window: from the first planned request to when the load generator
  finished. The load generator is sized for a revert of up to 30 s, so the
  recovery after the confirmed revert is at least 60 s unless the revert is
  slower; then `run.recovery_truncated` is true.
- The manifest has the specified fields plus `label`, `run` (host timing),
  `reset`, `loadgen` (summary), `export` and `checks`. A guard refuses to write a
  manifest that contains a fault key or the run's fault ID, name or type.
- Monitor output (vmstat.txt, raw docker stats, memory peaks) goes to
  `recordings/<label>/.raw/<run_id>/`, outside the run directory.
- A run counts as ok when injection was confirmed, every container is running and
  healthy afterwards, the recovery was not truncated, and no flag is set.

### D-113 Run monitors record stopped containers
- **Waiting for the owner** (owner review 5): stopped-container rows in docker_stats.csv change what the full view shows. Kept as implemented for debug runs.
- `docker stats --no-stream` lists only running containers. The run monitor also
  runs `docker ps -a` for the compose project each sample and writes a row with the
  state and empty values for each stopped container. hostmon.py is unchanged
  (baseline sessions 2 and 3 use it).

### D-114 Reset before every run
- **Accepted** (owner review 5: applies PLAN.md experiment protocol step 1).
- Start any stopped container and wait up to 90 s for all to be running and
  healthy; mock_llm fault mode `none`; `pkill stress-ng` in the checker (exit 1, no
  match, is normal); normal checker policy installed, reloaded and its hash read
  back; Redis `FLUSHALL`; every Toxiproxy toxic removed and every proxy enabled. A
  failure stops the run before load starts.

### D-115 Jaeger restarted in the reset before every run
- **Accepted** (owner review 5); the restart before each run stays (D-119).
- 2026-11-29, after the first F1 debug run (an operational failure, not a
  measurement or RCA result); proposed.
- Found: Jaeger was OOM-killed (exit 137, OOMKilled true) at its 768m limit while
  the recorder listed traces after the F1 debug run. It had run since 2026-11-28
  22:01 UTC and held every trace since then (calibration, capacity test, baseline
  session 1, the debug run), about 50,000, the `max_traces` cap of D-019. Session
  1 alone took it to 457 MiB, so the cap of 50,000 does not fit 768m; the STAGE1.md
  estimate (about 6 runs) did not account for memory.
- Fix without a config change (deploy/ stays as it was for baseline session 1):
  the reset restarts the jaeger container and waits for its query API before each
  run. Traces are exported after every run, so nothing is lost; the store then
  holds one run (about 15,000 traces at 40 rps).
- Jaeger was started again at 04:01 Warsaw time with an empty store; the smoke
  test passed. Baseline session 2 (05:00) runs with a fresh Jaeger, session 1 ran
  with one that had been filling for about an hour; noted for the owner.
- The F1 debug run r_fc9fa5cffa1f5872 has no traces or metrics (export failed);
  it is incomplete and is repeated.

### D-116 Injector and runner fixes after the F4 debug run
- **Accepted** (owner review 5).
- 2026-11-29, after the F4 debug run failed (an operational failure, not a
  measurement); proposed.
- Found: `docker top <id> -o args` fails on Docker 29 ("Couldn't find PID field in
  ps output"). F4's verify raised, the runner stopped with stress-ng running and no
  revert; stress-ng ended on its own 150 s timeout (checked: none left, stack
  healthy, smoke test passed at 04:42).
- Fixes: `docker top <id> -o pid,args`, PID column dropped when parsed. If inject or
  verify raises (not a False), the injector reverts at once, best effort, then
  re-raises, so a fault never stays in after an error. The runner stops its
  monitors exactly once on any error and logs "run aborted" in injector.log. An
  error still stops the batch.
- The F4 run r_20a3604c603f4ab5 is incomplete and is repeated.

### D-117 Gateway Redis timeout 50 ms -> 200 ms (rule D-103 applied)
- **Accepted** (owner review 5).
- 2026-11-29, after results (baseline session 2); owner rule D-103 applied as
  written.
- Session 2 (05:00 Warsaw, 40 rps, seed 100, `out/baseline/20261129T040000Z-session-2`
  on the server): 42 Redis-step 503s of 23763 scored requests = 0.177%, above the
  0.1% limit. Every other check passed (trace completeness 1.00000, loadgen lag
  p99 3.84 ms, total memory peak 910.7 MiB, steal mean 0.005%, no restarts).
- `GATEWAY_REDIS_TIMEOUT_S=0.2` set for the gateway in compose.yaml; only the
  gateway container is recreated. Session 2 is run again (label session-2b).
- Session 1 (0.088%, pass) ran at 50 ms; session 2b, session 3 and every later run
  use 200 ms. The debug runs made before this change (F1, F2, F3) used 50 ms.
- The rule was written for the baseline. The debug runs also showed Redis-step
  503s at 50 ms in normal operation (F1 baseline window 0.35%, F3 fault window
  13.8% under gateway CPU saturation).

### D-118 F4: stress-ng with --temp-path /tmp
- **Accepted** (owner review 5).
- 2026-11-29, after the F4 debug runs (no injection was confirmed in either);
  proposed. Not a fault redesign: same tool, workers, timeout and container.
- Found: in the checker container (user `app`, working directory `/app` owned by
  root) stress-ng aborts at once with "temp-path '.' must be readable and
  writeable". Both F4 debug attempts therefore applied no CPU load; the second
  was correctly recorded as `injection_verified: false`.
- Fix: `--temp-path /tmp` added to the stress-ng command (FAULTS.md updated).

## Owner review 5, 2026-11-29 (after the night run)

Entries in this section: 2026-11-29. Accepted: D-115 to D-118. D-109, D-110,
D-111 and D-114 accepted as applying existing rules. D-112 and D-113 wait for the
owner: they decide what the recordings hold, so what the methods can see.

### D-119 Infrastructure headroom: toxiproxy 256m, Jaeger max_traces 25,000 and 1.5g
- Owner; after results. Rule: infrastructure must never be the bottleneck.
- Cites: toxiproxy OOM-killed at its 128m limit in debug runs r_535c939da3630ed0
  (F3, 09:22:43, anon-rss 126.5 MiB) and r_71ff6dd391127cac (F4, 09:48:30,
  anon-rss 125.1 MiB); Jaeger OOM-killed at 768m after the first F1 debug run
  (about 50,000 traces held, D-115).
- toxiproxy `mem_limit` 256m; Jaeger `mem_limit` 1.5g and `max_traces` 25,000. The
  Jaeger restart before each run (D-115) stays.
- Sum of `mem_limit` values is now 3456m (PLAN.md planned 2496m), above the
  brief's "whole stack under ~3 GB" if that is read as the sum of limits.
  Measured total peak use in the baselines was 813 to 911 MiB. Flagged for the
  owner; applied as instructed.

### D-120 Incident time = when the injector issues the command
- Owner; after results (debug runs F2 and F5: the fault was in effect 0.8 to 1.1 s
  before the confirmation).
- `incident.json` holds `inject_issued_at` for every fault and for control runs.
  `inject_confirmed_at` stays in ground_truth.json as before. Supersedes the
  FAULTS.md line "Incident time given to RCA methods: inject_confirmed_at".
- The scored fault window in FAULTS.md, `[inject_confirmed_at, revert_issued_at]`,
  and the 120 s hold (counted from confirmation) are not changed by this; flagged
  for the owner.

### D-121 Load headroom rule (logged before the runs)
- Owner; before results (no run at these rates yet).
- Candidates in order: 30 rps, then 20 rps. At each candidate one F3 and one F4
  debug run (F3's R from the D-110 rule: 8.55 rps at 30, 5.70 rps at 20).
- A candidate passes if, in both runs:
  1. no container is OOM-killed or restarted (container state before and after
     the run, and cgroup `memory.events` `oom_kill` unchanged for every container);
  2. the gateway's CPU is throttled for at most 10% of the fault window, measured
     as the increase of cgroup `cpu.stat` `throttled_usec` over the fault window
     divided by its length (fault window: issue of the injection to issue of the
     revert); the share of throttled CFS periods is reported next to it;
  3. load generator schedule lag p99 over the whole run is at most 50 ms (D-079);
  4. trace completeness is at least 0.99 (manifest).
- The highest passing candidate becomes the load rate. If 20 rps fails, stop and
  report. The new rate replaces 40 rps (D-107) for every later run and baseline
  session.
