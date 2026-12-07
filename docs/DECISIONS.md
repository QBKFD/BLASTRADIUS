# Decisions

Report files named in this document (STAGE1.md, DAY_REPORT.md, MORNING_REPORT*.md,
TEST_COMPLETE.md) are sections of [docs/archive/REPORTS.md](archive/REPORTS.md)
since 2026-12-02.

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
- **Superseded in part by D-157** (Caddy and root login): Caddy stays on, PermitRootLogin prohibit-password. The loadgen output directory part stands.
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

### D-112 Recorder follows RECORDING_FORMAT.md (rca-methods, D-147)
- **Accepted with a guard by D-163** (owner review 7).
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
- **Accepted** (owner review 7).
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

## Merged from branch rca-methods, 2026-11-29

The branch's decisions R-01 to R-33 are renumbered D-122 to D-154 (R-NN became
D-(121+NN)); each heading keeps its old number. Text unchanged apart from the
numbers. Their status as on the branch: all made 2026-11-28 or 2026-11-29 before
results, proposed on the branch; owner review 2026-11-29 accepted D-122 to D-146
(R-01 to R-25) with notes on D-123, D-139 and D-142 below. No recording from the
real system was read on the branch; every test used synthetic recordings. No
threshold was fitted to data; each is a named parameter with a default, to be
tuned on dev runs only.

## Methods (from rca-methods): LLM budget guard

### D-122 Ledger entry kinds and committed spend (was R-01)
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

### D-123 Price file and exchange rate (was R-02)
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

### D-124 A failed call stays counted; release only when known not billed (was R-03)
- If the call raises (timeout, connection error, API error), a `fail` entry is
  written and the reservation stays open, counted at its worst case. The guard
  cannot tell whether the provider billed it.
- `release` removes an open reservation. It is meant for outcomes known not to be
  billed (a batch item reported `errored` or `expired`, or a call checked in the
  provider console). Whether errored and expired batch items are unbilled was not
  checked on this branch; check before relying on it.

### D-125 Reservation uses counted input tokens, margin parameter 1.0 (was R-04)
- Worst case = ceil(counted input x `input_token_margin`) x input price +
  `max_tokens` x output price. Default margin 1.0, which is PLAN.md as written.
- If actual cost ends above the reservation (input count differs from the count
  endpoint), the `settle` entry has `exceeded_reservation: true`. If this shows up
  on dev calls, raise the margin.

### D-126 Cache tokens costed at full input price (was R-05)
- No prompt caching is planned. If a response reports cache write or read tokens,
  they are added to input tokens at the full input price. This overstates cost.

### D-127 Backend protocol; Anthropic SDK not added yet (was R-06)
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

### D-128 Batch chunks (was R-07)
- `chunk_size(items)` returns how many items from the front fit in the remaining
  budget; `reserve_many(items)` reserves a chunk all or nothing. Batch submission
  itself is not written yet.

## Methods (from rca-methods): Recording loader and views

### D-129 Trace file format expected by the loader (was R-08)
- **Amended by D-147** (RECORDING_FORMAT.md).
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

### D-130 Metrics file format expected by the loader (was R-09)
- **Amended by D-147** (RECORDING_FORMAT.md).
- PLAN.md leaves the format to stage 2. Proposed: `metrics.json.gz` (or
  `metrics.json`) holding one Prometheus `/api/v1/query_range` response, or a JSON
  list of them, with raw counter values (no `rate()`), step = scrape interval.
  Exactly one `metrics.*` file per run.
- A series that is absent for some samples is read as stopped there (killed
  target, staleness marker). A counter that drops is a reset. A series first seen
  more than 1.5 scrapes after its job's first sample is read as starting from 0
  (prometheus_client creates a label child on first use).

### D-131 Topology description given to methods (was R-10)
- `rca/topology.py`: components, call edges (gateway calls redis, checker,
  mock_llm), Prometheus job per component, and the Toxiproxy listen ports that
  identify a client span's target (16379 redis, 18001 checker, 18002 mock_llm;
  `db.system = redis` also identifies redis). A test checks it against
  `deploy/toxiproxy.json`, `deploy/prometheus.yml` and the gateway settings.
- This is the "topology description" PLAN.md allows in stage 5. It carries no
  fault information. Without it, every client span has `server.address =
  toxiproxy` and the callee is only visible from the callee's own server span,
  which is missing exactly when the callee is down.

### D-132 What the app-only view keeps (was R-11)
- **Amended by D-147** (RECORDING_FORMAT.md).
- Series whose `job` label is gateway, checker or mock_llm, except `up` and
  `scrape_*`. This keeps the services' own process metrics
  (`process_cpu_seconds_total`, `process_resident_memory_bytes`): they come from
  the services' `/metrics`, so they are application data. The methods on this
  branch do not use them.
- Both views drop `prompt_id` and `prompt_label` from the loadgen log (D-072).
  `manifest.json` is in neither view.

### D-133 Views are cut at incident time + 120 s by default (was R-12)
- **Amended by D-147** (RECORDING_FORMAT.md).
- `load_view` cuts at incident + 120 s unless told otherwise, the longest
  evidence window in PLAN.md. The fault lasts 120 s, so the recovery period is
  never shown to a method. `View.cut` gives the 15, 30 and 60 s cuts.
- "Observable by the cut" means: spans that ended, metric and docker and vmstat
  samples taken, and loadgen requests whose response came back (send time +
  latency) by then.

### D-134 Container names (was R-13)
- **Amended by D-147** (RECORDING_FORMAT.md).
- docker stats rows are matched to components by compose service name, with or
  without the `<project>-` prefix and `-<n>` suffix (`blastradius-checker-1`).
  The docker_stats.csv columns expected: `ts, container, cpu_pct, mem_bytes,
  mem_limit_bytes` (CPU percent of one core, as `docker stats` prints it).
  `host_vmstat.csv`: `ts` plus the vmstat column names; `st` is steal.

### D-135 Synthetic recordings (was R-14)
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

### D-136 Shared feature layer (was R-15)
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

### D-137 Minimum events per feature (was R-16)
- A share, percentile or mean needs at least `min_events = 5` events in the
  window or bin, otherwise the feature is left out. Default, not tuned.

### D-138 Client call outcomes (was R-17)
- ok, throttled (429), http_5xx, http_4xx from the HTTP status; without a status,
  an error span is a timeout if an exception type or the status message contains
  "timeout", otherwise a connection error.

## Methods (from rca-methods): RCA methods

### D-139 Rule baseline structure and default thresholds (was R-18)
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

### D-140 Baseline window (was R-19)
- Both methods compare against [incident - 105 s, incident - 5 s), clipped at the
  start of the recording. 100 s fits inside the 120 s minimum baseline phase, so
  the 30 s settle is never used. The 5 s gap is there because a fault can act
  between inject issue and confirm, before the incident time (for example
  `docker compose stop` returns after the container has exited). Both are
  parameters.

### D-141 Statistical method: bins, z-scores, threshold (was R-20)
- 10 s bins; a last bin shorter than 5 s is dropped, so the 15 s cut has one
  incident bin. z = direction x (mean of incident bins - mean of baseline bins) /
  max(sd of baseline bins, floor). Floors: 0.02 for shares, max(1 ms, 5% of the
  baseline mean) for times, max(1 point, 5%) for CPU percent. At least 3 baseline
  bins. Anomalous at z >= 3. All defaults, not fitted.
- On synthetic data (6 extra seeds, all cuts) one control run got a false alarm at
  the 15 s cut (checker verdict share, few events per bin). Left as is: the floor
  and threshold are tuned on dev runs, not on synthetic data.

### D-142 Latency without resource evidence is typed added_latency (was R-21)
- Both methods type a latency rise as cpu_saturation (or memory_saturation) only
  when container data shows that resource saturated. Without container data (the
  app-only view) the type is added_latency.
- Consequence: for F4 in the app-only view both methods name the right component
  with the wrong fault type, by construction. The alternative, defaulting to
  cpu_saturation because that is the only latency fault in the catalog, uses
  catalog knowledge the methods are not supposed to have.
- **Accepted** (owner review 2026-11-29). The F4 app-only test expects
  (checker, added_latency).

### D-143 Statistical method: what is scored and how candidates are ordered (was R-22)
- Scored: served/called ratio, connection error, timeout, 5xx and 429 shares,
  latency and exclusive time, categorical shares (two-sided), metric presence and
  `up`, container presence, CPU, memory. Not scored: request rates, because a
  callee's rate is set by its caller (traffic to checker and mock_llm falls in F2,
  traffic to mock_llm falls in F5 and F6).
- Order: anomalous components without an anomalous callee, then other anomalous
  components, each by score, each with its anomalous fault types by z; then
  "none"; then the remaining components with their best type.

### D-144 Categorical output shifts (was R-23)
- A shift in the share of any low-cardinality string or bool span attribute value
  (at most 10 values in the view), or of a single-label counter's label value,
  is read as misconfiguration. Not specific to the checker: on this system it picks
  up `checker.verdict` and `checker_verdicts_total`, and also `gateway.decision`.
- The rules accept a shift only when no error rule fired. The statistical method
  does not; it often lists (gateway, misconfiguration) below the root cause,
  because `gateway.decision` moves with every fault.

### D-145 Host steal not used by the methods (was R-24)
- `host_vmstat.csv` is loaded in the full view but neither method reads it. Steal
  is a host property, not a candidate component; it is for the sensitivity
  analysis.

### D-146 Method interface (was R-25)
- `diagnose(view, incident_time, params=None) -> Diagnosis`: pure functions, no
  I/O, same output for the same input. `Diagnosis` has ranked, unique
  `Candidate(component, fault_type)` pairs and a free-form evidence dict that is
  not scored. Compute time, tokens and cost (PLAN.md interface) are measured by the
  stage 3 runner around the call, not inside it.

## Methods (from rca-methods): Night run, 2026-11-29

All entries below: 2026-11-29, before results. Source noted per entry.

### D-147 Recording format fixed (RECORDING_FORMAT.md) (was R-26)
- Owner (the nine rules); proposed (details). Amends D-129, D-130, D-132, D-133, D-134.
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
- Consequence for D-132: the loader now reads two manifest fields
  (`phases.settle_end`, `loadgen_timeout_s`) and nothing else from it. The manifest
  must not hold any fault field; a test checks the synthetic one.
- The loader still tolerates the D-129 variants (bare `resourceSpans` lines, enum
  names, duplicate spans) and a single metrics response instead of a list.

### D-148 Scorer definitions (was R-27)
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

### D-149 Failures, exclusions and missing diagnoses (was R-28)
- Proposed.
- A method that raises on a run gets a wrong diagnosis on every metric; the error
  is kept and failures are counted per method and view (same rule as D-061 for
  LLM answers).
- Runs with `injection_verified` false are dropped before scoring and listed.
- A family method or the baseline missing any fault run in the full view stops the
  evaluation with an error instead of testing on fewer runs (PLAN.md: the family is
  methods scored on all fault runs). Two diagnoses for the same run, method and
  view are an error.

### D-150 Seeded random baseline (was R-29)
- Proposed (PLAN.md stage 3 lists it).
- Shuffles the five candidate components (including "none") and gives each a
  uniformly random fault type out of the eight; seeded by a seed and the incident
  time only. Expected top-1 and top-3 component accuracy 0.20 and 0.60. Its
  expected pair top-1 accuracy on a fault run is 1/5 x 1/8 = 1/40, not the 1/33
  PLAN.md prints (uniform over 33 pairs). The printed 1/33 and 3/33 stay as the
  reference lines. Not in the primary family.

### D-151 LLM evidence summary content (was R-30)
- Proposed.
- `rca/llm_method.py` builds one plain-text summary per run and view: a header
  with the windows (times relative to the incident), the topology description
  (`topology.describe()`, the same facts the other methods get), a legend of
  feature names, then per component every feature from `rca/features.py` as
  "baseline -> incident", the loadgen status mix, failed client calls in the
  incident window grouped by caller, callee and exception type, and a timeline of
  five features in 30 s bins.
- Values only, no z-scores and no rule verdicts, so the LLM is not a copy of the
  other methods. Same baseline window as the other methods (D-140), clipped at the
  settle end (D-147).
- `served_rate` is left out for a component with no server spans in the whole
  view (redis), where a 0 would mislead.
- The topology text states the call order (redis, then checker, then mock_llm only
  if the checker allows the request). That is from PLAN.md's system description,
  not the fault catalog.

### D-152 Evidence budget and token estimate (was R-31)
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

### D-153 Answer schema and strict parser (was R-32)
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
  the scorer records as a failed diagnosis (D-149).

### D-154 Prompt and request (was R-33)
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
  fills it. Amends D-127.

## After the merge, 2026-11-29

### D-155 Load rate 30 rps (rule D-121 applied)
- 2026-11-29, after results (D-121 headroom runs); owner rule applied as written.
- Candidate 30 rps, D-119 limits, Redis timeout 200 ms, seed 905:
  - F3 (R 8.55 rps) r_4325a2c5d20e76d1: no OOM kill or restart; gateway throttled
    5.9 s of 120.8 s = 4.85% of the fault window (throttled CFS periods 9.86%);
    loadgen lag p99 3.91 ms; trace completeness 1.0. Pass.
  - F4 r_9e9e545b5502313e: no OOM kill or restart; gateway throttled 2.7 s of
    120.9 s = 2.25% (periods 6.04%); lag p99 4.47 ms; trace completeness 1.0. Pass.
- 30 rps is the highest candidate and passes, so 20 rps was not run. 30 rps
  replaces 40 rps (D-107) for every later run and baseline session. F3's R at
  30 rps: 8.55 rps (D-110 rule).
- Note: the throttled-periods share for F3 (9.86%) is close to 10%; the rule uses
  throttled time (4.85%).

### D-156 Baseline sessions 1, 2, 2b and 3 superseded
- Owner. They ran at 40 rps (and sessions 1 and 2 at the 50 ms Redis timeout).
  Their files stay in `out/baseline/` on the server, each with a SUPERSEDED.txt;
  their numbers stay in this log (D-107, D-117) and the night report.
- New sessions at 30 rps and 200 ms: A (2026-11-29, about 13:45), B (about 18:00),
  C (2026-11-30, about 07:00), each through `scripts/baseline-session.sh` under the
  server lock: Jaeger restart, then the D-102 collector.

### D-157 Shared server: Coach backend, Caddy and SSH are off limits
- Owner, 2026-11-29. The server is shared with the owner's Coach backend (its public domain is not
  recorded here because this repository is public). Caddy must stay on (it serves
  the Coach backend), and SSH must stay at `PermitRootLogin prohibit-password`.
  Never change Caddy, ufw, SSH settings, `/etc/coach-backend`, `/opt/coach-backend`
  or the coach-backend services. Host port 8000 belongs to the Coach backend.
- Supersedes the Caddy and root-login part of D-105 (2026-11-28 23:34: Caddy
  stopped and disabled, PermitRootLogin no), which locked root key login out
  overnight. The owner restored `PermitRootLogin prohibit-password` in
  `/etc/ssh/sshd_config` and `sshd_config.d/10-hardening.conf` on 2026-11-29
  11:14. Caddy is re-enabled from the owner's Coach work, not from this project.
- BLASTRADIUS does not bind host port 8000 (the gateway's 8000 is inside its
  container, not published; D-077).
- Coach backend load: its service (uvicorn on 127.0.0.1:8000) is idle unless the
  owner uses it; its backup timer runs at 03:30 Europe/Berlin plus up to 15
  minutes, outside baseline sessions B (18:00) and C (07:00). Coach activity
  during a session would show as host noise (vmstat, steal).

## Owner review 6, 2026-11-29 (after the 30 rps debug runs)

All entries below: 2026-11-29, owner, before any dev recording.

### D-158 Client calls cut off by a timeout end with status ERROR, error.type "timeout"
- Owner; **before dev data. It changes what the methods see**: during the F2 and F5
  Toxiproxy stall, the gateway's timed-out calls now carry an error.
- Found: the OpenTelemetry API records only exceptions that subclass Exception
  (`use_span`: "Record only exceptions that inherit Exception class but not
  BaseException"). A call cancelled from outside raises CancelledError, a
  BaseException, so its client span ended with status UNSET and no event. This hit
  the gateway's Redis call (`asyncio.wait_for` at the 200 ms limit): in the 30 rps
  F2 debug run 2095 of 3577 Redis spans in the fault window had no error. The
  httpx instrumentation catches Exception only too, but the gateway's httpx calls
  use httpx's own timeouts, which raise `httpx.ReadTimeout` (an Exception) and are
  recorded as ERROR with that exception event (default HTTP semconv mode sets no
  `error.type`); D-138 classifies them as timeouts.
- Fix in our code (`common/telemetry.py`): `call_with_timeout` runs the call as a
  task; a span processor on the tracer provider (`TimedCallSpanProcessor`)
  registers every client span started inside it, from any instrumentation (the
  async redis pipeline wrapper calls no request hook). On timeout, while those
  spans are still open, it sets status ERROR with description "timeout",
  `error.type = "timeout"` and a TimeoutError exception event, then cancels the call
  and raises TimeoutError. The gateway's Redis step uses it; redis-py's socket
  timeouts are set to 1.5 x the limit, so the 200 ms limit always decides and the
  marking is uniform. The limit itself is unchanged.
- D-138 then classifies these spans as "timeout" (exception type TimeoutError).
- Tests (`tests/unit/test_timeout_spans.py`, real redis and httpx
  instrumentation, a TCP server that never answers): plain `wait_for` leaves the
  span UNSET (the old behaviour); `call_with_timeout` marks Redis and httpx spans;
  a successful call is not marked; httpx's own timeout is ERROR; the gateway
  returns 503 and its Redis span is marked.
- Deployed by rebuilding the app image; baseline session A ran before it (D-161).

### D-159 Memory limits total at most 4 GB; actual peak reported per run
- Owner. Replaces "whole stack under about 3 GB" in PLAN.md. Limits now total
  3456m (D-119). Each run's manifest reports `checks.memory_peak_mib` (per
  container) and `checks.memory_total_peak_mib` (per-sample total), from the run's
  docker_stats.csv. A unit test checks the 4 GB bound on compose.yaml.

### D-160 Scored fault window starts at inject_issued_at
- Owner. Scored fault window: `[inject_issued_at, revert_issued_at]`, the same start
  as the incident time (D-120). The 120 s hold still counts from
  `inject_confirmed_at`. Both times stay in ground_truth.json.
- The scorer's `Truth` now carries `fault_window_start`, `fault_window_end` and
  `inject_confirmed`. No current score uses a time window (scores compare
  diagnoses with the ground-truth labels per run), so no number changes.
  FAULTS.md updated.

### D-161 Baseline session A ran before the instrumentation fix
- Owner. Session A (2026-11-29 13:41, 30 rps, PASS) ran with the gateway image
  before D-158. It had 0 Redis-step 503s, so no timed-out Redis span exists in it,
  but its image differs. Sessions B (18:00) and C (2026-11-30 07:00) run after the
  fix.
- Results (after results, recorded 2026-11-30): B (2026-11-29 18:00) PASS, 17913
  scored, Redis-step 503 0, loadgen lag p99 3.69 ms, steal mean 0.020% max 1%,
  trace completeness 1.0, total RAM peak 733.6 MiB. C (2026-11-30 07:00) PASS,
  17913 scored, Redis-step 503 0, lag p99 3.14 ms, steal mean 0% max 0%, trace
  completeness 1.0, total RAM peak 966.7 MiB.

### D-162 F2 and F5 keep their injection; Toxiproxy stale-DNS stall documented; F4 symptoms revised
- Owner. F2 and F5 keep stopping or killing the container (it keeps the full-view
  evidence); no fixed IPs, no proxy disabling. The Toxiproxy stale-DNS stall is
  documented in FAULTS.md under F2 and F5 as known harness behaviour (what
  happens, why, that it is a race, and that every method sees the same
  recordings).
- Seen after this decision, in the F5 rerun r_50937f4fb8a5ea49: the stall can
  outlast the fault (one dial hung 134.5 s, ending 13.7 s after the revert; calls
  kept timing out until about 64 s after the revert). Added to the FAULTS.md
  note. No harness change made; a pre-run proxy check is proposed to the owner.
- F4's expected symptoms in FAULTS.md now say: checker span median about 1.3
  times, p95 about 6 times (revised after debug run r_a7d0fb858bb3f6ce). The fault
  is unchanged.

## Owner review 7, 2026-11-30

All entries below: 2026-11-30, owner, before any dev recording. D-113 accepted.

### D-163 D-112 accepted, with a whitelist guard on what methods read
- Methods may read only: the incident time (`incident.json`), the topology
  description (`rca/topology.py`), the settle marker (`manifest.phases.settle_end`)
  and the view data (traces, metrics, loadgen requests without `prompt_id` and
  `prompt_label`, and in the full view docker_stats and vmstat). The loader also
  reads `manifest.loadgen_timeout_s` to know when a timed-out request becomes
  visible (D-149 cuts); it does not reach the methods as a value.
- Manifest extras (`run` timing, `reset`, `loadgen`, `export`, `checks`, `label`,
  `flags`, `trace_completeness`, images, config hashes, seeds) are for the scorer
  and audits only. `rca/recording.py` lists the whitelisted manifest fields in
  `METHOD_MANIFEST_FIELDS`.
- Tests: changing every manifest extra leaves the view unchanged; a fault run and
  a control run with the same seed give views with the same field sets (view and
  each record type) and the same timings relative to the incident (settle marker,
  view end, data start); the runner writes the same manifest keys for a fault run
  and a control run.

### D-164 Reset waits for every Toxiproxy proxy to answer before load starts
- Owner. Before load starts, every Toxiproxy proxy must answer a test connection
  within 1 s (from inside the compose network: Redis PING through the redis proxy,
  `GET /healthz` through the gateway, checker and llm proxies). The reset retries
  for up to 120 s; if a proxy still does not answer, the run fails before
  recording (no load, no injection) and is run again with the same seed (same
  load seed and baseline jitter, new run id); the failed attempt's injector.log is
  kept under `<root>/.reset-failed/`. After 3 failed attempts for one run the batch
  stops.
- A stall inside the recording window (D-162) stays in the data.


## Night plan 2, 2026-11-30

### D-165 Seed ranges for dev and test; dev order seed 10001
- 2026-11-30 23:05, before results (no dev run recorded yet); proposed (PLAN.md
  says "dev seeds" but defines none). Flagged for the owner.
- Schedule seeds: dev 10000 to 19999, test 20000 to 29999. Debug runs used 900 to
  907. Each run's load seed and baseline jitter come from the schedule seed and
  run index (D-109), so dev and test runs never share them by construction.
- The runner refuses `--label dev` with a seed outside the dev range and still
  refuses `--label test`.
- Tonight's dev batch: schedule seed 10001; its seeded order (D-030) is written
  to `recordings/dev/.schedule/seed-10001.json` on the server before the first run.

### D-166 Dev set: 5 runs per fault plus 5 controls
- Owner (night plan 2). 35 dev runs at 30 rps (D-155), label "dev", replacing the
  3 per fault plus 3 controls of D-031 for the dev set. The test set count is
  unchanged. A run whose reset fails is rerun with the same seed (D-164); no run
  is dropped because of its symptoms.

### D-167 Tuning procedure for the rule baseline and the statistical method
- Owner (night plan 2, task 3); details proposed. Written 2026-11-30 23:15,
  before any dev accuracy was computed or seen (the dev batch is still
  recording; no method has been run on a dev recording).
- Data: the dev runs of D-166 (label "dev", order seed 10001). Runs with
  `injection_verified` false are dropped (D-149) and listed. Views cut at incident
  time + 120 s (D-133), the default and primary evidence window.
- Done separately for each method (rules, statistical) and each view (full,
  app-only): four independent searches. The app-only search does not look at the
  full-view result.
- Grid (cartesian product, values in the order listed; every parameter not listed
  stays at its default):
  - rules (`RuleParams`): share_rise {0.1, 0.2, 0.3, 0.5}; served_ratio_max
    {0.1, 0.2, 0.3}; throttle_rise {0.05, 0.1, 0.2}; latency_ratio {1.5, 2.0,
    3.0}; cpu_ratio {1.5, 2.0, 3.0}. 324 settings. Fixed at default: baseline_s
    100, gap_s 5, present_max 0.2, up_max 0.5, cpu_min_pct 50, mem_frac 0.9.
  - statistical (`StatParams`): z_threshold {2.0, 2.5, 3.0, 4.0, 5.0}; bin_s {5,
    10, 20}; share_sd_floor {0.01, 0.02, 0.05}; rel_sd_floor {0.02, 0.05, 0.1}.
    135 settings. Fixed at default: baseline_s 100, gap_s 5, min_bin_fraction
    0.5, min_baseline_bins 3, time_sd_floor_s 0.001, cpu_sd_floor_pct 1.0.
  - Feature parameters (`FeatureParams`) stay at their defaults for both methods.
- Score of a setting: top-1 component accuracy over the dev fault runs (D-148).
  A method error on a run counts as wrong (D-149).
- Selection, in order: (1) highest top-1 component accuracy; (2) fewest false
  alarms on the dev controls (top-1 not "none"); (3) simpler setting = fewest
  parameters different from their defaults; (4) earliest in the grid order above.
- Reported for each search: the chosen setting; its top-1 and top-3 component and
  pair accuracies, per fault and pooled, with Wilson CIs; false alarms; the default
  setting's numbers for reference; the number of settings tied at the best
  accuracy. Descriptive only, no further tuning: per-fault breakdown and a
  leave-one-run-out estimate (for each dev run, select on the other runs with the
  same rule and score the held-out run).
- The random baseline is not tuned. The LLM method is not touched (night plan 2,
  task 5). Nothing is frozen by this procedure (D-042 freeze is a separate step).

### D-168 Tuning result (D-167 applied): defaults kept for both methods and views
- 2026-12-01, after results (dev accuracy); procedure D-167 applied as written on
  the 35 dev runs (30 fault, 5 control, none excluded), cut 120 s. Full output:
  `results/tuning/dev-10001.json`.
- Chosen settings, all four searches: the defaults (`RuleParams()` and
  `StatParams()`), because every search hit the ceiling and the third tie-break
  (fewest parameters off default) picked the default from the tied settings:
  | Method, view | Top-1 component | Settings tied at best | False alarms | Top-1 pair |
  |---|---|---|---|---|
  | rules, full | 30/30 (Wilson 0.89 to 1.00) | 324 of 324 | 1 of 5 | 30/30 |
  | rules, app-only | 30/30 | 243 of 324 | 0 of 5 | 25/30 (F4 0/5) |
  | statistical, full | 30/30 | 125 of 135 | 0 of 5 | 30/30 |
  | statistical, app-only | 30/30 | 125 of 135 | 0 of 5 | 23/30 (F4 0/5, F2 3/5) |
- Per fault, top-1 component: 5/5 for every fault, method and view.
  Leave-one-run-out (descriptive): 30/30 in every search; false alarms as above.
- The rule baseline's false alarm (full view) is control r_d09613a501e5964a:
  mock_llm memory_saturation at 0.9867 of the limit. That run's docker_stats
  memory for mock_llm included about 195 MiB of reclaimable kernel slab (cgroup
  memory.stat, checked during the batch), so the figure overstates real use.
- Nothing is frozen (D-042 is a separate step). The LLM method was not touched.


## Night plan 3, 2026-12-01

### D-169 Prompt tuning procedure for the LLM method (dev, Haiku 5.5)
- Numbered D-168 when written; renumbered to D-169 on 2026-12-01 because main
  used D-168 for the D-167 tuning result (D-170). Content unchanged.
- Owner (night plan 3, task 4: at most 3 variants, each run once with Haiku on
  all dev runs, full view, selection by top-1 component accuracy, then fewer
  false alarms, then shorter prompt, app-only uses the chosen variant); details
  proposed. Written 2026-12-01 03:56, before any LLM diagnosis of a dev run was
  read or scored. So far the LLM has been called on 5 dev runs per model for
  the token measurement (night plan 3, task 3); those answers were written to
  files and not read or scored, and they are not used here.
- Data: the 35 dev runs of D-166 (order seed 10001), all verified. Full view,
  cut at incident time + 120 s (D-133). Model `claude-haiku-5-5`, request as
  D-154 (effort low, max_tokens 8000, structured output, same system prompt
  and schema for every variant). Standard Messages API through the budget
  guard. Each variant is run once per run; nothing is re-run (D-061, D-153).
- Variants (only the user message differs; each adds one block to V1 so the
  effect of each block is separate; V2 and V3 are not combined):
  - **V1 baseline**: the D-151 summary as built today (`build_summary`):
    topology, legend, per-component values baseline -> incident, loadgen
    status mix, failed client calls, 30 s timeline. Budget and drop order
    D-152.
  - **V2 baseline + span trees**: V1 plus a section "Request span trees".
    Traces are grouped by tree shape: each span is a node (service, span
    kind, span name), children sorted, the root is a span without a parent in
    the trace. A trace belongs to the baseline or incident window by its root
    span's start time (same windows as V1). For the 8 shapes with the largest
    trace count in either window: traces per second in each window, and per
    node the median duration (seconds) and the share of spans with status
    error, baseline -> incident. Shapes are listed by incident count, then
    baseline count. Under the D-152 budget this section is dropped first,
    before the timeline.
  - **V3 baseline + per-component before/after table**: V1 plus a markdown
    table, placed before the per-component values, with one row per component
    and feature for these features when present in either window:
    calls_rate, served_ratio, err5xx_share, conn_err_share, timeout_share,
    throttle_share, latency_p50, excl_p50, m_up, d_present, d_cpu,
    d_mem_frac. Columns: baseline, incident, incident minus baseline. Plain
    numbers; no z-scores, flags or verdicts (D-151). Not dropped under the
    budget (it is part of the component section).
- Score of a variant: top-1 component accuracy over the 30 dev fault runs
  (D-148). A parse failure, refusal or max_tokens stop counts as wrong
  (D-153), as does an API error (D-149).
- Selection, in order: (1) highest top-1 component accuracy; (2) fewest false
  alarms on the 5 dev controls (top-1 component not "none"); (3) shorter
  prompt = lower mean input tokens per call as counted by the API over the 35
  calls; (4) variant order V1, V2, V3.
- The app-only view uses the chosen variant without its own selection run.
  App-only dev runs are not part of this procedure.
- Reported for each variant: top-1 and top-3 component and pair accuracy,
  pooled with Wilson CIs and per fault; false alarms; parse failures and stop
  reasons; input and output tokens (mean, max); cost. Descriptive only.
- Caveat for the report: the same 35 dev runs are used for the rules and
  statistical tuning (D-167) and here; choosing among 3 variants on 30 fault
  runs gives a small optimistic bias, so dev accuracy is not a result.
- Nothing is frozen by this procedure (D-042 freeze is a separate step).

### D-170 Merge and freeze decisions (owner, 2026-12-01)
- Owner, 2026-12-01, after dev results (D-168, D-169), before any test run.
- D-165 dev/test seed ranges confirmed.
- Ceiling: proceed to test without re-recording or adding faults. The 15/30/60 s
  cuts and pair metric differentiate.
- Memory artefact (docker stats reclaimable slab): keep as is, document in
  README. One control false alarm is data.
- D-153 parser/schema: keep current schema. V2 has 0 parse failures.
- D-168/D-169 renumbered to resolve collision.
- Haiku test calls: standard API, not batch.
- Ledger: append both worktrees' ledger lines on merge (append-only).
- Server IP scrubbed from HEAD (remains in history; no force push).

### D-171 Freeze record (D-042) and test runs enabled
- 2026-12-01, after dev results, before any test run; proposed (D-042 requires
  these values logged here before the test set is recorded; D-170 freezes them).
- Method code: the commit tagged `v0.1-freeze`.
- Rule baseline: `RuleParams()` defaults (D-168): share_rise 0.3,
  served_ratio_max 0.2, throttle_rise 0.1, latency_ratio 2.0, cpu_ratio 2.0.
- Statistical method: `StatParams()` defaults (D-168): z_threshold 3.0, bin_s 10,
  share_sd_floor 0.02, rel_sd_floor 0.05.
- LLM method: summary variant V2 (D-169), both views. Prompt sha256
  `feab43fa4664909587bbcc5f2a59e8b30c2489f762b81f0d54be750a40400983`
  (`prompt_sha256("v2")`). Models `claude-haiku-5-5` and `claude-opus-5-5`,
  effort low, max_tokens 8000, structured output (D-154). The code default
  variant is still V1, so test scoring passes V2 explicitly.
- Evidence cut 120 s (D-133) as primary; 15, 30 and 60 s cuts scored as planned.
- The runner accepts `--label test` only with a test seed (20000 to 29999,
  D-165) and only when `v0.1-freeze` is an ancestor of HEAD with a clean tree.

### D-172 Test set is the 92 recorded runs
- Owner, 2026-12-02, after the test recording, before any test run was scored.
- The test set is the 92 runs of order seed 20001 (TEST_COMPLETE.md): F1 15,
  F2 14, F3 14, F4 10, F5 10, F6 15, controls 14, all verified. The batch
  stopped at the deadline before run 93; runs 93 to 140 of the schedule are not
  recorded and their seeds stay unused. No resume, no further test runs.
- Reported accuracy is per fault and pooled over these counts, with Wilson CIs;
  the unequal class sizes are stated wherever pooled numbers appear.

### D-173 Test analysis on the 92 runs, written before any test diagnosis
- 2026-12-02, after the test recording, before any method ran on a test run;
  owner (Opus on the standard API); details proposed. Adapts PLAN.md "Planned
  metrics", "Preregistered primary comparison" and the LLM budget section to D-172.
- Deviation, logged here: the freeze entry (D-171) did not list the primary family
  or the LLM subset run ids, and no steal threshold was fixed after stage 1
  (D-028). Both lists are fixed now, before scoring; the steal analysis becomes
  descriptive (below). Prices were not re-read at the freeze: the guard uses
  `llm_spend/prices.yaml` as read on 2026-11-25.
- Primary comparison: top-1 component, full view, cut 120 s, sample 1, the 78 test
  fault runs pooled. Family: statistical and LLM Haiku 5.5, each against the rule
  baseline; exact McNemar, Holm, alpha 0.05; paired bootstrap 95% CI of the
  difference (10,000 resamples, seed 0). Random baseline and Opus are descriptive.
- Rule baseline, statistical method, random baseline: every run, both views, cuts
  15, 30, 60 and 120 s, frozen defaults (D-168, D-171).
- LLM, variant V2, effort low, max_tokens 8000 (D-171), standard Messages API for
  both models (D-170 for Haiku; owner for Opus, replacing D-060's batch API):
  Haiku sample 1 on all 92 runs in both views at 120 s; Opus 5.5 on the subset,
  full view, 120 s, sample 1; Haiku on the subset, full view, samples 2 and 3 at
  120 s and sample 1 at 15, 30 and 60 s. Jobs in that order. No answer is re-run;
  an API error or parse failure counts as wrong (D-061, D-149, D-153).
- LLM subset: seeded (`subset:20001`), stratified, 8 runs per fault plus 12
  controls, drawn from the run ids alone: `results/test/subset-20001.json`
  (sha256 `6ab088085b8cf1feb50094b85f8f1ad1827c656a79dff6139f6633fa9569af1b`).
- Steal: per-run mean and max over the fault window reported as a distribution;
  no runs excluded.
- Estimated LLM cost: Haiku 484 calls about EUR 0.29, Opus 60 calls about EUR 1.47;
  total project spend about EUR 1.93 of the EUR 3 cap.
- Driver: `scripts/evaluate.py` (subset, free, llm, report); `report` rebuilds
  results.json and results.md from the stored diagnoses.

## v0.1 write-up, 2026-12-02

### D-174 Rule false alarms on the test controls: all mock_llm memory_saturation
- 2026-12-02, after test results; record only, no method or score change (D-170:
  keep the memory artefact as is and document it).
- Source: the stored rule diagnoses (full view, cut 120 s) and the runs'
  `docker_stats.csv`. The 5 rule false alarms on the 14 test controls (results.json)
  all have top-1 (mock_llm, memory_saturation): r_0d9759001d9777a1,
  r_73cd59f6e7a0fd8f, r_74cfdb80b9100b66, r_965e3b15a455af46, r_b65ce5560cdda991.
- mock_llm memory over its limit in `docker_stats.csv`, whole run: those 5 runs
  start at 0.876 to 0.927 and peak at 0.929 to 0.982; the other 9 controls start
  at 0.666 to 0.825 and peak at 0.721 to 0.877. The rule fires at 0.9 (D-139).
- Reclaimable kernel slab inside that figure was confirmed with cgroup
  `memory.stat` on one dev control (D-168, about 195 MiB). Test recordings hold
  `docker stats` only, so for the test runs the slab cause is inferred from the
  same pattern, not measured.

## v0.2 owner answers, 2026-12-02

### D-175 Answers to the V02_DESIGN.md open questions
- Owner, 2026-12-02, after v0.1 test results, before any v0.2 code, recording or
  method run. V02_DESIGN.md updated to match.
1. Project LLM cap raised from EUR 3 to **EUR 10** (amends the EUR 3 cap of PLAN.md
   and D-054). **Option B**: the batch path in the budget guard is built (D-060,
   D-128), and Opus 5.5 runs on every v0.2 test run, full view, 120 s, sample 1,
   through the Message Batches API.
2. False alarms on controls become a **second preregistered comparison**: false
   alarm rate on the test controls, each method against the rule baseline, exact
   McNemar on paired control outcomes. Holm runs over both families together
   (top-1 component and false alarm), alpha 0.05.
3. G11 (redis network_loss) uses **netem via `nsenter` and `tc`** on the redis
   container's network namespace only. A **post-run check** lists the qdiscs in
   that namespace and in the host's root namespace and logs them per run; the run
   fails if a netem qdisc is left anywhere.
4. Toxiproxy stale-DNS stall: handled as in v0.1 (D-162, D-164). Revisited only if
   the v0.2 debug runs show reset failures.
5. Decoy restart target: the **worker**.
6. Recording **pauses around the Coach backup window** (03:30 Europe/Berlin): no
   run starts if it would overlap the pause.
7. **One fault is injected at the gateway.** Proposed condition (details proposed,
   for owner review): G15 gateway misconfiguration, the gateway's checker timeout
   set to 20 ms through its admin config reload; the checker stays healthy, the
   gateway fails closed on timeouts, so the symptoms point at the checker.
8. **10 runs per condition** in the test set.
- Count note (needs owner confirmation): with G15 there are 15 fault conditions and
  3 control types, so 10 per condition gives 180 test runs (150 fault, 30
  controls), not the 170 of the open question, which was written for 14
  conditions. V02_DESIGN.md uses 180; blocks are 18 runs. Budget at 10,000 input
  and 300 output tokens per call: new spend EUR 7.04, project total EUR 8.92 of
  EUR 10 (Opus batch on 180 runs EUR 4.55); breaks the cap above about 12,000
  input tokens per call, which the pre-freeze measurement checks (D-064).

### D-176 v0.2 build details (branch v02)
- 2026-12-02, before any v0.2 recording, capacity measurement or method run on
  v0.2 data; proposed (choices made while building V02_DESIGN.md and D-175).
  Nothing has run on the server.
- **Code layout.** v0.2 services, faults, schedule and runner CLI are in
  `src/blastradius/v02/`; compose and configs in `deploy/v02/`. v0.1 stays as at
  `v0.1-freeze` apart from shared changes listed below; v0.1 tests still pass.
- **Ports.** Service ports gateway 8000, checker 8001, mock_llm 8002, retriever
  8003, worker 8004 (inside the compose network only). Admin ports 19001 to 19005
  on 127.0.0.1. Nine Toxiproxy proxies (`deploy/v02/toxiproxy.json`, generated
  from `v02/topology.py` and kept equal by a test).
- **Retriever.** Embedding: hashed bag of words and word pairs, 256 dimensions,
  L2-normalised, plus chained SHA-256 CPU work (`RETRIEVER_EMBED_ITERATIONS`,
  default 4000, to be calibrated on the server). Cache key `emb:<sha256 prefix>`,
  TTL 60 s. The cache outcome (hit, miss, error) is a span attribute only, not a
  metric (D-069). Corpus: the 7 injection sentences of the prompt set
  (`deploy/v02/retriever/index.yaml`); G09 loads an index with an empty corpus.
- **Checker policy** (`deploy/v02/checker/policy.yaml`): threshold 0.9; 3 keywords
  weigh 1.0 and 4 weigh 0.5; similarity term weight 1.0, counted at similarity
  0.42 or more. Measured on `data/prompts.jsonl` (no system run): benign prompts
  reach at most 0.35 similarity, malicious at least 0.475. Normal: 100 of 100
  malicious and 0 of 1900 benign blocked. Retriever unreachable (fallback) or
  empty index: 47 of 100 malicious blocked, 0 benign. So G05/G06/G08/G09 shift
  the checker's block share from about 5% to about 2.4%.
- **Worker.** Redis Streams consumer group `workers` on stream `audit` (gateway
  trims it to about 10,000 entries). Own pending messages are read again every
  10 s. Metrics: `worker_messages_total{result}`, `worker_queue_pending`,
  `worker_queue_oldest_pending_age_seconds`. The consume span is a child of the
  gateway's `audit publish` producer span (traceparent in the message).
- **G12** on/off cycles run inside the checker (start time set by the admin call);
  the injector writes the on-periods into ground truth `params.on_periods`
  (new optional `observed` step in `injector.execute`).
- **G14** ballast grows the worker's anon memory to 95% of `memory.max` in 8 MiB
  steps over 30 s, writing every page. The revert starts the worker again if it
  was OOM-killed.
- **G15** is a config file swap plus reload (gateway checker timeout 0.02 s), as
  F6 and G09 are.
- **Controls** keep `fault_id` "none" (the scorer's control marker); the type is
  in `fault_name` (control_plain, control_restart, control_load_spike) and in
  `params.decoy`. C2 is `docker compose restart -t 10 worker`. C3's spike (x1.5,
  60 s, from the placebo incident time) is part of the load generator's schedule,
  drawn from its own seeded stream; without a spike the schedule is unchanged.
- **netem (G11).** `sudo -n nsenter -t <pid> -n tc qdisc add dev eth0 root netem
  loss 10%` on the redis container; the host's `tc` binary in the container's
  network namespace only. **Needs a sudoers rule on the server for `nsenter`**,
  which is a server change: owner decision before any v0.2 debug run. The
  post-run check (`v02/clients.qdisc_check`) reads the host and redis qdiscs; a
  netem qdisc left, or a namespace it cannot read, fails the run and stops the
  batch. The reset refuses to start a run with netem present; it never removes
  it silently.
- **Schedule.** Blocks of the 18 conditions in a seeded order; schedule written
  once (refuses to overwrite); `--resume` reads it back, checks it matches the
  arguments and runs the indices not in runs.jsonl (which now records the
  schedule index). Proposed seed ranges as V02_DESIGN.md: dev 30000 to 34999,
  test 35000 to 39999, freeze tag `v0.2-freeze`. Pause: no run in progress
  between 03:25 and 03:50 Europe/Berlin (D-157 backup at 03:30 plus up to 15 min).
- **Memory recording.** `docker_stats.csv` gains `mem_anon_bytes` (cgroup
  memory.stat anon, same sample); `cgroup.csv` (raw, not in recordings) gains
  memory.current, memory.max, anon, file, slab_reclaimable and
  slab_unreclaimable. `d_mem_frac` uses anon over the limit when the column is
  present, docker stats memory otherwise, so v0.1 recordings score as before.
- **Batch path** (`llm/batch.py`). Errored, expired and canceled items keep their
  reservation open by default (`release_unbilled=False`), because whether they are
  billed is still unchecked (D-124); each is resubmitted once (D-060). Default cap
  in code raised to EUR 10 (D-175).
- **Shared code changed** (v0.1 behaviour unchanged, tests pass): runner hooks
  (`fault_for`, `reset_fn`, `post_run`, `config_files`) and pause windows in
  `experiment/run.py`; compose file parameter in `experiment/server.py`;
  `ComposeControl.restart`; loadgen `--spike-*` options.
- **Not built yet**: the v0.2 headroom check script (V02_DESIGN.md capacity rules
  1 to 6), the methods' v0.2 topology description and features (dev step 5),
  the evaluation driver for v0.2 and the batch call site for Opus.

### D-177 Owner answers on D-176; v0.2 run counts cut to 12 conditions and 96 test runs
- 2026-12-02, before any v0.2 recording, capacity measurement or method run on
  v0.2 data. Owner, except where marked proposed.
1. **G15** stays at 20 ms for now. In the debug runs the share of the gateway's
   checker calls that time out during the fault window is logged; if it is under
   50%, an entry proposing 8 to 10 ms is written before the freeze.
2. **G11 without a sudoers change** (supersedes the `sudo nsenter` part of D-175
   item 3 and of D-176). tc runs in a throwaway sidecar container that joins the
   redis container's network namespace:
   `docker run --rm --network container:<redis id> --cap-add NET_ADMIN --user 0
   --entrypoint tc blastradius-app:v02 qdisc ...`. The app image gains the
   `iproute2` package (proposed: reuses the pinned base image, no new image).
   The host's root namespace is read the same way with `--network host` and no
   added capability. The post-run qdisc check (fail the run, stop the batch) and
   the reset refusal stay, both through the sidecar.
3. **Batch items** reported errored, expired or canceled stay counted as spent
   (`release_unbilled=False`). Whether the provider bills them is **unverified**.
4. **Run counts** (owner: cut for speed, about 12 conditions, 8 test runs and 2
   dev runs each; the selection below is proposed). Supersedes D-175 item 8 and
   the 180 test runs confirmed earlier the same day.
   - **12 conditions**: 9 faults and the 3 controls.
     | Kept | Why |
     |---|---|
     | G01 mock_llm 503 5% | low extreme of the graded errors, near the noise |
     | G03 mock_llm 503 50% | high extreme |
     | G06 retriever +500 ms | above the checker's 300 ms timeout: fallback, no errors |
     | G09 retriever empty index | deep and silent |
     | G10 redis down | shared dependency, fail open and CPU fallback |
     | G11 redis 10% packet loss | shared dependency, network type |
     | G12 checker intermittent 500s | intermittent |
     | G14 worker memory 95% | async component; tests the anon memory fix (D-174) |
     | G15 gateway checker timeout | fault at the entry point (D-175 item 7) |
     | C1, C2, C3 | plain control, worker restart decoy, load spike decoy |
   - **Dropped**: G02 (middle grade); G04 rate limit, G07 retriever CPU and G08
     retriever crash (v0.1 F3, F4 and F5 moved deeper; G10 keeps an unavailable
     fault); G05 +50 ms (G01 keeps a near-noise condition); G13 worker crash (G14
     keeps the worker). `cpu_saturation` and `rate_limited` are no longer
     injected and stay in the label vocabulary. All 15 stay defined in code; G04
     and G07 remain usable as headroom stress runs (debug label only).
   - Component balance: mock_llm 2, retriever 2, redis 2, checker 1, worker 1,
     gateway 1.
   - **Counts**: debug 1 per condition (12 runs); dev 2 per condition (24 runs, 2
     blocks, about 3.2 h); test 8 per condition (96 runs: 72 fault, 24 controls,
     8 blocks, about 12.8 h at 480 s per run, so 2 nights: 6 blocks, then 2).
   - **Power** (exact McNemar, paired; Holm over the 6 tests of both families, so
     the first test needs p < 0.05/6 = 0.0083 and the last p < 0.05; power given
     at both bounds). "Back" is the share of runs where the rule baseline is right
     and the method wrong (discordance against the method).
     | Comparison | n | Scenario | Power at 0.0083 | at 0.05 |
     |---|---|---|---|---|
     | top-1 component | 72 | +0.15, back 0 | 0.86 | 0.97 |
     | top-1 component | 72 | +0.20, back 0.05 | 0.67 | 0.87 |
     | top-1 component | 72 | +0.10, back 0 | 0.43 | 0.74 |
     | top-1 component | 150 (old plan) | +0.10, back 0.05 | 0.50 | 0.75 |
     | false alarm | 24 | rules 0.35 vs 0.00 | 0.64 | 0.90 |
     | false alarm | 24 | rules 0.25 vs 0.00 | 0.23 | 0.58 |
     | false alarm | 30 (old plan) | rules 0.35 vs 0.00 | 0.88 | 0.98 |
     Differences of 0.15 to 0.20 in top-1 component are detectable; 0.10 is not.
     The false-alarm family loses most: the v0.1 gap (rules 5 of 14, statistical
     0 of 14) would be found with probability 0.64 at the strict bound.
     Not taken: 10 runs per control type (+6 runs, 102 in total) would restore
     0.88 for that scenario.
   - **Wilson 95% CI widths**: per condition at n = 8: 8 of 8 is 0.68 to 1.00;
     4 of 8 is 0.22 to 0.78. Pooled fault runs at n = 72: 65 of 72 is 0.81 to
     0.95; 36 of 72 is 0.39 to 0.61. Controls at n = 24: 0 of 24 is 0.00 to 0.14;
     8 of 24 is 0.18 to 0.53.
   - **Dev caveat**: 2 runs per condition gives the D-167 and D-169 tuning 18
     fault runs and 6 controls (v0.1 had 30 and 5).
   - **LLM budget** at 10,000 input and 300 output tokens per call: dev prompt
     tuning 72 Haiku calls EUR 0.09; pre-freeze measurement EUR 0.26; Haiku on
     96 runs x 2 views EUR 0.24; Haiku extras on a 60-run subset (5 per
     condition) EUR 0.38; Opus on all 96 runs by batch EUR 2.43; reserve EUR 1.00.
     New spend EUR 4.40, project total EUR 6.28 of EUR 10 (EUR 7.75 at 15,000
     input tokens, EUR 9.23 at 20,000).
5. **Capacity check built offline** (`blastradius.v02.capacity`; the "not built
   yet" item of D-176), as the owner asked; not run. `survey` reads host state
   only (nproc, /proc/meminfo, /proc/pressure, `docker stats`, `systemctl
   list-units`, `systemctl show`, `systemctl list-timers`). v0.2 runs now sample
   `MemAvailable` every 2 s (raw `meminfo.csv`) and record the Coach units before
   (`manifest.reset.coach`) and after (`manifest.checks.post_run.coach`) each run.
   `evaluate` applies rules 1 to 6 per run and picks the rate in the order 30,
   20, 15, or stops (rule 5 failed anywhere, or 15 rps failed). The Coach units
   are found by the pattern `coach-backend*` (proposed; check against the
   survey). The G15 timeout-share log of item 1 is a debug-run procedure, not
   code yet.

### D-178 Fault visibility check before any method runs; block rate and queue depth in the evidence
- 2026-12-02, before any v0.2 recording or method run on v0.2 data. Owner
  (review pasted 2026-12-02); implementation details proposed. The review's last
  sentence was cut off ("Make sure block rate and queue metrics a..."); read as
  "are in every method's evidence".
- **Visibility check.** After the v0.2 debug runs and before any method runs on
  v0.2 data, `python -m blastradius.v02.visibility <debug roots>` checks that
  each fault moved at least one raw signal the methods receive: errors,
  latency, block rate, CPU, anon memory or queue depth (plus presence and the
  load generator's view). It reads the full view at the primary cut, the same
  files the methods get (D-163); ground truth only labels the condition.
  Windows as the methods use: baseline incident - 105 s to - 5 s (D-140), fault
  window incident to + 120 s, 10 s bins. A signal is visible when the two window
  means differ by more than max(3 standard errors of the difference, a floor),
  or it appears or disappears. Floors: shares 0.02 (block rate 0.01), latency 5%
  of baseline (at least 1 ms), CPU 5 points, anon memory 0.02 of the limit,
  queue 5 messages, presence 0.2. Faults with no visible signal are listed and
  reported to the owner; the fix goes into the evidence, not the fault. Controls
  are listed with what moved, as a check on the thresholds.
- The same report gives the G15 log of D-177 item 1: `calls->checker.error_share`
  in the fault window is the share of the gateway's checker calls that failed
  (timeouts are recorded as errors, D-158).
- **Block rate in the evidence** (checked, no change needed in the feature
  layer): the checker's `checker.verdict` span attribute (`attr:checker.verdict=
  block`), its `checker_verdicts_total` counter (`m_attr:verdict=block`) and the
  gateway's `gateway.decision` (`attr:gateway.decision=blocked`) are features
  for every method; the LLM summary prints them in every variant (unit test).
- **Queue depth in the evidence** (new): gauges named `worker_queue_*` are read as
  `m_gauge:<name>` (mean over the window). Other gauges stay out, so v0.1
  recordings give the same features as before. `worker_messages_total{result}`
  is already a categorical counter (`m_attr:result=failed`).
- **Gap before the methods can use any of this on v0.2 data** (dev step 5 of
  V02_DESIGN.md; not done): `rca/topology.py` (components, callees, jobs, proxy
  ports, container names), the app-only job list in `rca/recording.py`, the LLM
  answer schema's component list and the random baseline's candidates are still
  v0.1. Until they are switched, every method ignores retriever and worker
  data, including the queue gauges. The rule baseline has no rule that reads the
  block share without an error rule firing first (D-144) or the queue depth; the
  statistical method does not score `m_gauge:` features. Those changes are
  method changes made before the freeze through the D-167 and D-169 dev
  procedures (owner: allowed then, not after).
- **G09 margin** (estimate, no run): at 20 rps the checker sees about 200 calls
  per 10 s bin; its block share falls from about 5% to about 2.4% (D-176), about
  4 standard errors against the check's 3. Visible, with little margin; the
  debug runs decide.
- **G07**: the review lists retriever CPU (G07) among the faults likely to
  separate the methods; D-177 dropped it from the schedules. Not changed here;
  owner decision.

### D-179 G07 back, 30 controls, 110 test runs; methods made v0.2-aware (amends D-177, D-178)
- 2026-12-02, before any v0.2 recording or method run on v0.2 data. Owner, except
  where marked proposed.
1. **G07 (retriever CPU) back** in the schedules: 10 fault conditions (G01, G03,
   G06, G07, G09, G10, G11, G12, G14, G15) and 3 control types. Component
   balance: retriever 3, mock_llm 2, redis 2, checker 1, worker 1, gateway 1.
   `rate_limited` stays uninjected; `cpu_saturation` is injected again.
2. **Counts.** Test: 8 per fault, 10 per control type: 80 fault runs, 30
   controls, **110 runs** (8 blocks of the 13 conditions plus 6 extra control runs
   dealt over the first 6 blocks; about 14.7 h at 480 s per run, 2 nights).
   Dev (proposed): 2 per fault, 3 per control type, 29 runs (2 blocks plus 3
   extra controls; about 3.9 h). Debug: 1 per condition, 13 runs. Runner:
   `--plan test` or `--plan dev`.
   - Power (exact McNemar, Holm over the 6 tests of both families; at the
     strict bound 0.05/6 and at 0.05):
     | Comparison | n | Scenario | Power, strict / loose |
     |---|---|---|---|
     | top-1 component | 80 | +0.15, back 0 | 0.93 / 0.99 |
     | top-1 component | 80 | +0.20, back 0.05 | 0.74 / 0.91 |
     | top-1 component | 80 | +0.10, back 0 | 0.55 / 0.82 |
     | top-1 component | 80 | +0.10, back 0.05 | 0.20 / 0.44 |
     | false alarm | 30 | rules 0.35 vs 0.00 | 0.88 / 0.98 |
     | false alarm | 30 | rules 0.25 vs 0.00 | 0.49 / 0.80 |
     | false alarm | 30 | rules 0.30 vs 0.05 | 0.33 / 0.62 |
   - Wilson 95% CIs: per fault at n = 8 as D-177 (8 of 8: 0.68 to 1.00); per
     control type at n = 10 (0 of 10: 0.00 to 0.28); pooled faults at n = 80
     (72 of 80: 0.81 to 0.95; 40 of 80: 0.39 to 0.61); all controls at n = 30
     (0 of 30: 0.00 to 0.11; 10 of 30: 0.19 to 0.51).
   - LLM budget at 10,000 input and 300 output tokens per call: dev tuning 87
     Haiku calls EUR 0.11; pre-freeze measurement EUR 0.26; Haiku 110 runs x 2
     views EUR 0.28; Haiku extras on a 65-run subset (5 per condition) EUR 0.41;
     Opus on all 110 runs by batch EUR 2.78; reserve EUR 1.00. New EUR 4.84,
     project EUR 6.71 of EUR 10 (EUR 8.38 at 15,000 input tokens; EUR 10.05 at
     20,000, which breaks the cap: the pre-freeze measurement decides, D-064).
3. **Methods made v0.2-aware** (before any v0.2 data; details proposed):
   - `rca/topology.py` gains a `Topology` type. `V01` is the old module
     constants, unchanged; `V02` comes from `v02/topology.py`. A view carries
     its topology (`load_view(..., topology=V02)`); features, rules, the
     statistical method, the random baseline and the LLM summary, prompt, schema
     and parser read components, callees, jobs, ports and container names from
     it. The app-only view keeps the jobs of the view's topology.
   - V02 description given to every method: components, calls, the per-request
     order (redis counter, checker asking retriever, mock_llm if allowed, audit
     event to a redis stream; the worker reads the stream on its own schedule
     and calls mock_llm and retriever), which components have server spans and
     metrics, jobs and the proxy port map. No failure handling and no fault
     information (as v0.1's description).
   - Rule baseline: blames the deepest components that fired (a component is
     ranked only if no component it calls, directly or not, fired; on v0.1 this
     is exactly "callees first, gateway only if none fired"). With the v0.2
     defaults (`independent_output_rules`), a change in a block share
     (`...verdict=block`, `...decision=blocked`) of at least 0.02 fires
     misconfiguration on its own, even when an error rule fired, and a rise of
     `m_gauge:worker_queue_pending` of at least 20 fires latency (typed by
     container resources). Both thresholds are untuned defaults for the dev
     procedure (D-167). v0.1 keeps `RuleParams()` (D-171).
   - Statistical method: `m_gauge:` features are scored (one-sided rise, latency
     group, typed by resources; SD floor 1 message or 5% of the mean).
   - LLM: prompt, schema enum and legend per topology; the legend adds
     `m_gauge:`; the parser rejects a component outside the view's topology.
     v0.1 prompt texts and hashes are unchanged.
   - **v0.1 reproduces exactly**: `tests/unit/test_v01_golden.py` compares rules,
     statistical and random candidates and the sha256 of every LLM request body
     (V1, V2, V3) on the synthetic recordings, both views, all cuts, with a golden
     file written by the code before these changes (commit 2f3d0b4). On the 92
     real v0.1 test recordings, the free methods were re-run and compared with
     the stored test diagnoses, and the LLM request bodies were hashed before and
     after the change (result in the report of this entry's commit).
   - Not done yet: random-guess baselines in `eval/scoring.py` assume 5
     candidates (v0.2 has 7, and 6 x 8 + 1 = 49 pairs); the v0.2 evaluation
     driver.
4. **G09**: if the visibility check (D-178) finds G09 not visible in the debug
   runs, propose raising the malicious share of the load mix for all runs,
   before dev. The fault itself is not changed.
- **Server work approved** (owner), under the lock, in order, stopping on any
  failure: (a) capacity survey (read only), report the Coach units found, stop
  if none match `coach-backend*`; (b) stop the v0.1 stack cleanly and build the
  v0.2 images on branch v02; (c) headroom runs per the six rules, pick the rate;
  (d) debug runs, then the visibility check and the G15 timeout share. Nothing
  of the Coach backend is stopped, restarted or changed. Stop and report before
  dev runs.

### D-180 Capacity survey result; rule 6 reads Coach units as before/after
- 2026-12-02, after results (host survey only; no v0.2 container ran yet).
- Survey (`blastradius.v02.capacity survey --sample-s 600`, read only, under
  the lock, v0.1 stack up and idle): 4 CPUs; MemTotal 7.76 GiB, MemAvailable
  6.30 GiB, minimum over 10 minutes 6.27 GiB; no swap; CPU steal mean 0.04%,
  max 0.13%; CPU pressure some avg300 2.88, memory and io pressure 0.
- Coach units matching `coach-backend*`: `coach-backend.service` (active,
  running, 52 MiB), `coach-backend-backup.timer` (active, waiting; next run
  03:39 CET, inside the D-175 pause) and `coach-backend-backup.service`
  (inactive: a one-shot the timer starts).
- Fix (proposed, before any headroom run): rule 6 as first written required
  every unit to be active, which the idle one-shot backup service never is. It
  now requires: units read, at least one active, none failed, and every unit
  active before the run still active after it (`coach_unchanged`).
- **D-179 item 3, real-data check** (after results; record only): on the 92
  v0.1 test recordings, the free methods (rules, statistical, random; both
  views; cuts 15, 30, 60, 120 s; 2,208 diagnoses) were re-run with the code
  before (37c5995) and after (c20d72c) the v0.2 method changes. Both equal the
  stored test diagnoses: 0 mismatches. The sha256 of the V2 LLM request body for
  every run, view and cut (736) is identical before and after.

### D-181 Headroom batch at 30 rps stopped by a harness bug in the proxy check
- 2026-12-02, after results (first v0.2 run attempt). Record and fix only.
- The headroom batch (debug, seed 9301, G10, G07, G04, C3 at 30 rps) stopped
  before its first run: the reset failed 3 times (D-164 rule) with "toxiproxy
  proxies not answering after 120 s: gw_redis, retriever_redis, worker_redis".
  No load was sent and no fault was injected; the three failed attempts are in
  `recordings/v02/headroom-30/runs.jsonl` and `.reset-failed/` on the server.
- Cause: the D-164 probe speaks Redis only to a proxy named exactly `redis`; the
  v0.2 Redis proxies have other names, so they got an HTTP request and never
  answered "200". A harness bug, not a capacity result. Fix: the probe also
  speaks Redis to names ending in `_redis`; a unit test probes every v0.2 Redis
  proxy name against a server that answers only PING.
- Per the owner's rule (stop on any failure) the server work stopped here.

### D-182 v0.2 dev set and tuning procedures, written before any dev data
- 2026-12-02, before any v0.2 dev recording; owner (run order, stop conditions,
  no freeze, no test runs), details proposed.
- **Gate** (owner): the dev set is recorded only if all hold: headroom passed at
  some rate; every fault is visible in at least one raw signal (D-178); the G15
  timeout share (gateway checker calls failing in the fault window) is at least
  50%; no Coach unit changed state in any run; no qdisc left after any run.
  Otherwise stop and report.
- **Dev set**: label dev, seed 30001 (D-176 range), `--plan dev` (D-179: 2 per
  fault, 3 per control type, 29 runs, written once, resumable), at the load
  rate the headroom check picks.
- **Rules and statistical tuning**: D-167 as written (cut 120 s, both views,
  selection by top-1 component accuracy, then false alarms, then fewest
  parameters off default, then grid order; leave-one-run-out descriptive), on
  v0.2 views (`--topology v0.2`). The rules grid is D-167's plus `block_shift`
  (0.01, 0.02, 0.05) and `queue_rise` (10, 20, 50), applied to the v0.2 rule
  defaults (2,916 settings); the statistical grid is D-167's (135 settings).
  Rule features are computed once per run and view (they depend only on the
  windows); the result is the same as calling the method per setting.
- **LLM prompt tuning**: D-169 as written (Haiku 5.5, variants V1, V2, V3, each
  once on every dev run, full view, cut 120 s, effort low, max_tokens 8000;
  selection by top-1 component accuracy, then false alarms, then mean input
  tokens, then variant order; app-only uses the chosen variant), on v0.2 views
  (`--topology v0.2`), standard API through the budget guard with the EUR 10
  cap. About 87 calls, about EUR 0.11 at 10,000 input tokens.
- Where: the dev recordings are copied read-only from the server to this Mac
  (sftp), and both tunings run here (2 workers for D-167: 8 GB of memory).
- Not done: no freeze (D-042), no test recording, no method change from the dev
  results without a new entry.

### D-183 v0.2 load rate 20 rps (headroom rules applied)
- 2026-12-02, after results (headroom runs); rules of V02_DESIGN.md "Capacity
  plan" applied as written by `blastradius.v02.capacity evaluate`.
- 30 rps (seed 9302, 16:39 to 17:12 UTC): G10, G07 and G04 pass all six rules;
  C3 (load spike x1.5, 45 rps for 60 s) fails rule 3 with load generator lag
  p99 101.18 ms (limit 50 ms). Other values at 30 rps: lag p99 4.0 to 4.4 ms,
  trace completeness 1.0 (C3 0.99992), MemAvailable at least 5.34 GiB, largest
  throttled share 0.089 (mock_llm, G04), no restart or OOM kill, Coach units
  unchanged. Candidate fails.
- 20 rps (seed 9201, 17:12 to 17:44 UTC): all four runs pass all six rules:
  lag p99 3.6 to 4.2 ms, trace completeness 1.0, MemAvailable at least
  5.51 GiB, largest throttled share 0.074, no restart or OOM kill, Coach units
  unchanged.
- **Load rate 20 rps** for every v0.2 run; G04 rate limit 11.4 rps by the
  estimate (0.3 x 1.9 x 20; G04 is a headroom-only condition). Run length about
  8.3 minutes.

### D-184 Debug runs and gate: stopped before dev (G09 not visible, G15 share 0.28)
- 2026-12-02, after results (13 v0.2 debug runs, seed 9401, 20 rps, 17:45 to
  19:25 UTC). Record only; no change made. Proposals below need the owner.
- Debug runs: 13 of 13 ok and injection verified; post-run qdisc check clean
  and every container healthy after each run. Expected restarts only: redis
  (G10), the worker (C2 decoy), and the worker in G14 (the 95% ballast ended in
  an OOM kill, which D-176 anticipated; the revert started it again).
- Gate (`blastradius.v02.gate`, D-182): **fails**, so the dev set was not
  recorded and no tuning ran.
  - 1 headroom passed (20 rps, D-183): yes.
  - 2 every fault visible: **no**. G09 (retriever empty index) moved no signal.
    Checker block share 0.0453 -> 0.0285 (limit 0.0212), checker verdict counter
    0.0443 -> 0.0276 (limit 0.0185), gateway blocked share and client 403 share
    0.045 -> 0.029 (limit 0.0215); about 200 checker calls per 10 s bin. The
    plain control moved the same shares by +0.010. Every other fault moved at
    least two signal kinds (errors, latency, block rate, CPU, anon memory,
    queue depth, presence, client).
  - 3 G15 share at least 50%: **no**. 0.279 of the gateway's checker calls failed
    in the fault window (675 of 2,383); gateway blocked share 0.054 -> 0.312.
    In the baseline 0.462 of checker calls take longer than 20 ms in total;
    fewer fail because the httpx timeout applies per phase (connect, read), not
    to the whole call. Longer than 12 ms: 0.914; longer than 10 ms and 8 ms:
    1.000.
  - 4 Coach units unchanged in every headroom and debug run: yes.
  - 5 no qdisc left after any run: yes.
- **Proposal for G09** (owner rule D-179 item 4: raise the malicious share of the
  load mix for all runs, before dev; the fault is not changed): about 20%
  malicious prompts instead of 5%. Reasoning: the empty index removes the
  similarity term, which blocks the 53% of malicious prompts whose keyword
  weighs 0.5 (D-176), so the drop is 0.53 x the malicious share, while the bin
  noise grows with the square root of the share; the observed margin was 2.4
  standard errors at 5%, so about 4 times the share gives about 5. Cost: the
  prompt set is regenerated (`loadgen/prompts.py`, 400 of 2,000 malicious), the
  normal block share becomes about 20%, the policy calibration test is rerun;
  no fault, method or threshold changes.
- **Proposal for G15** (owner rule D-177 item 1: under 50% leads to 8 to 10 ms
  before the freeze): 10 ms. Every baseline checker call takes longer than
  10 ms, so close to all calls are expected to fail and the gateway to block
  almost every request: G15 then passes the bar but becomes a total fault, not a
  partial one. 12 ms would likely land between 50% and 90% but is outside the
  owner's range; a debug run of G15 checks whichever value is chosen.

### D-185 Owner answers to D-184: 20% malicious load mix, G15 at 12 ms
- 2026-12-02, after results (debug runs and gate, D-184); owner, details
  proposed where marked. Before any v0.2 dev recording.
1. **G09 visibility: load mix 20% malicious** for every v0.2 run (400 of 2,000
   prompts). Written as a new file `data/prompts_v02.jsonl` (same generator and
   seed, `--malicious 400`); `data/prompts.jsonl` (5%) stays for v0.1, so v0.1
   recordings and golden outputs are untouched (proposed). The v0.2 runner passes
   the new file to the load generator; it is in the v0.2 manifest's config
   hashes. No fault, method or threshold change.
   - Policy calibration rerun on the new set: normal operation blocks 399 of 400
     malicious and 0 of 1,600 benign prompts; one malicious prompt (p1165,
     similarity 0.418) is under the 0.42 floor, which was calibrated on the 5%
     set (lowest malicious similarity there 0.475). Thresholds unchanged by the
     owner rule; normal block share 0.1995. With the retriever unreachable or the
     index empty, 158 of 400 stay blocked (share 0.079): the G09 drop becomes
     about 0.12, about 10 standard errors at 20 rps (estimate).
2. **G15 checker timeout 12 ms** (owner widens the D-177 range). Target: 50% to
   90% of the gateway's checker calls failing in the fault window; the gate's
   condition 3 is now 0.5 <= share <= 0.9. Fault name
   `gateway_checker_timeout_12ms`.
- Next (owner): debug runs of G09, G15 and one plain control at 20 rps, then the
  gate with those runs replacing the earlier G09 and G15 runs (other conditions
  as D-182, over every headroom and debug run). Gate passes: dev set and the
  D-167 and D-169 tuning (LLM through the guard, cap EUR 10). G15 outside 0.5 to
  0.9: stop and report. No freeze, no test runs.

### D-186 Gate passed after D-185; dev set started
- 2026-12-02, after results (debug runs G09, G15, C1, seed 9403, 20 rps, 20:02
  to 20:26 UTC, after the stack was rebuilt with the 20% load mix and the 12 ms
  G15 config). Record only.
- All three runs ok, verified, qdisc clean, no container change.
- Gate (`blastradius.v02.gate`, debug runs of seeds 9401 and 9403, the later
  runs replacing G09, G15 and the plain control; headroom 30 and 20 rps):
  **passed**. G15: 0.805 of the gateway's checker calls failed in the fault
  window (band 0.5 to 0.9). G09 visible: block rate, client 403 share and anon
  memory. Every fault visible; Coach units unchanged in every run; no qdisc
  left.
- Control check (information, not a gate condition): the new plain control
  moved one anon memory signal over the visibility threshold; the restart decoy
  moved presence; the load spike moved CPU, latency and presence.
- Dev set started 20:27 UTC: label dev, seed 30001, `--plan dev` (29 runs), 20
  rps, `recordings/v02/dev` on the server.

### D-187 Freeze and test recording conditions after dev tuning
- 2026-12-02, during the dev recording, before any dev data was read; owner
  (conditions and steps), measurement details proposed.
- After the D-167 and D-169 tuning, freeze and record the test set without
  asking, if all of these hold:
  1. Dev set 29 of 29 ok and verified, no qdisc left after any run, no Coach unit
     changed state in any run.
  2. Tuning finished for rules, statistical and LLM, with no NEEDS JAKUB item that
     changes a method, the evidence or the recording.
  3. Not at ceiling: at least one method is below 100% top-1 component on the dev
     fault runs.
  4. Not at floor: no fault condition is missed by every method on all its dev
     runs.
  5. LLM spend so far under EUR 3 (ledger total).
- Measured (proposed): conditions 3 and 4 on the 20 dev fault runs, full view,
  cut 120 s, with each method's selected setting (rules and statistical from
  D-167, LLM Haiku with the D-169 selected variant). "Every method" means the
  three tuned methods; the random baseline is not counted.
- Then: run all tests, commit the freeze record, tag `v0.2-freeze` (prompt
  sha256 in the tag message), push, and record the 110 test runs under the
  server lock (label test, seed 35001 in the D-176 test range, `--plan test`,
  resumable schedule, Coach backup pause respected). Nothing is scored. Report
  TEST_COMPLETE when done (as a section of `docs/archive/REPORTS.md`, as the
  owner chose for reports on 2026-12-02).
- If any condition fails: stop after tuning and report the reason
  (MORNING_REPORT section of the same file).

### D-188 v0.2 dev tuning result; stopped before the freeze (D-187 condition 4 fails)
- 2026-12-03, after results (dev set seed 30001, 29 runs, 20:27 to 00:08 UTC;
  D-167 and D-169 tuning on this Mac). Record only; no method, evidence or
  recording change.
- Dev set: 29 of 29 ok and verified, qdisc clean after every run, Coach units
  unchanged in every run (2 runs per fault, 3 per control type).
- **D-167 selections** (cut 120 s; results/tuning/v02-dev-30001.json):
  - Rules, both views: v0.2 defaults with `share_rise` 0.1 and `block_shift`
    0.05 (2 off default). Full view top-1 component 12 of 20, false alarms 0 of
    9 (defaults 12 of 20, 1 of 9); app-only 10 of 20, 0 of 9. Leave-one-run-out
    full 7 of 20.
  - Statistical: full view `z_threshold` 2.5, `bin_s` 5, `share_sd_floor` 0.05
    (3 off default): 14 of 20, 0 of 9 (defaults 12 of 20, 1 of 9); app-only
    `z_threshold` 2.5, `share_sd_floor` 0.05: 12 of 20, 0 of 9.
- **D-169 selection** (Haiku 5.5, full view, cut 120 s;
  results/tuning/v02-llm-dev-30001.json): V2, top-1 component 15 of 20, false
  alarms 0 of 9, parse failures 0, prompt sha256 (v0.2)
  `b9c94c808db464b9e0aa1bc0f92be352022952383d715cd3702f6a8c33c24f74`. V1 9 of 20
  (8 parse failures), V3 8 of 20 (7 parse failures); every parse failure is the
  D-153 rule that a `none` component and a `none` fault type go together.
  Cost EUR 0.068 for 87 calls; ledger EUR 1.9417 settled, nothing open.
- **D-187 conditions**: 1 yes; 2 yes (no item that changes a method, the
  evidence or the recording); 3 yes (no method at 100%); 5 yes (EUR 1.94);
  **4 no**: G09 (retriever empty index) and G15 (gateway checker timeout
  12 ms) are missed by all three methods on both dev runs, top-1 component,
  full view. G09: rules checker, checker; statistical none, none; LLM checker,
  checker. G15: rules mock_llm, mock_llm; statistical checker, checker; LLM
  checker, checker. The LLM had the right component in its top 3 on 3 of these
  4 runs (G09 one run, G15 both).
- Per D-187: stopped after tuning. Not done: no freeze, no tag, no test runs.
  Server idle, v0.2 stack up, lock free.

### D-189 Owner overrides the D-187 floor condition for G09 and G15
- Owner, 2026-12-03, after the dev tuning results (D-188), before the freeze.
- The D-187 floor condition fired on G09 (retriever empty index) and G15
  (gateway checker timeout 12 ms). Both passed the D-182 visibility check (D-186)
  and the LLM ranked the true component in its top 3 on 3 of their 4 dev runs:
  the faults are visible but misleading, which is their design.
- The owner overrides the floor condition for these two. No change to faults,
  methods, evidence or schedule. Freeze and record the test set as D-187 says.

### D-190 Freeze record (D-042) for v0.2; test runs enabled
- 2026-12-03, after the dev results (D-188) and D-189, before any test run.
- Method code: the commit tagged `v0.2-freeze`.
- Rule baseline (both views): `rules.V02_FROZEN_RULE_PARAMS`, the v0.2 defaults
  (`independent_output_rules` on, D-179) with `share_rise` 0.1 and
  `block_shift` 0.05; others at default: served_ratio_max 0.2, throttle_rise 0.1,
  latency_ratio 2.0, cpu_ratio 2.0, queue_rise 20.
- Statistical method: `statistical.V02_FROZEN_STAT_PARAMS`: full view
  z_threshold 2.5, bin_s 5, share_sd_floor 0.05, rel_sd_floor 0.05; app-only
  view z_threshold 2.5, bin_s 10, share_sd_floor 0.05, rel_sd_floor 0.05; the
  rest at `StatParams()` defaults.
- LLM method: variant V2 (`llm_method.V02_FROZEN_VARIANT`), topology v0.2, both
  views. Prompt sha256
  `b9c94c808db464b9e0aa1bc0f92be352022952383d715cd3702f6a8c33c24f74`
  (`prompt_sha256("v2", V02)`). Models `claude-haiku-5-5` (primary family) and
  `claude-opus-5-5` (descriptive), effort low, max_tokens 8000, structured
  output (D-154).
- Random baseline: candidates from the v0.2 topology (D-179).
- Evidence cut 120 s primary; 15, 30 and 60 s as planned (D-133).
- `tests/unit/test_v02_freeze.py` checks the frozen settings against
  `results/tuning/v02-dev-30001.json` and `results/tuning/v02-llm-dev-30001.json`
  and the prompt hash.
- Test set: label test, seed 35001 (D-176 range), `--plan test` (D-179: 8 runs
  per fault, 10 per control type, 110 runs, resumable), 20 rps (D-183), G04 rate
  11.4 rps (not scheduled), Coach backup pause on. The runner accepts `--label
  test` only with a seed in 35000 to 39999 and only when `v0.2-freeze` is an
  ancestor of HEAD with a clean tree; it holds the server lock for the batch.
- The server's v0.2 image is the one built at ef3aa7b (dev set); no file the
  services or the runner read has changed since (only the three frozen-setting
  constants in `rca/`, docs and results), so no rebuild.
- Scoring plan for the test set (primary family, subsets) is written in a later
  entry before any method runs on a test run. Nothing is scored now.

### D-191 v0.2 test scoring plan, written before any test diagnosis
- 2026-12-03, during the test recording (73 of 110 runs done), before any method
  ran on a v0.2 test run; details proposed, following V02_DESIGN.md step 4,
  D-175 and D-179.
- Driver: `blastradius.scripts.evaluate_v02` (evaluate.py stays the v0.1 driver).
  Frozen settings from D-190. Every diagnosis is one file; nothing is recomputed
  or re-run (D-061). Checked on mini recordings with fakes
  (`tests/unit/test_evaluate_v02.py`) and on the dev set (free methods only:
  rules 12 of 20, statistical 14 of 20, 0 false alarms each, as D-188).
- Test set: the runs of seed 35001 under `recordings/v02/test` with
  `injection_verified` true; unverified runs are excluded and counted. If the
  batch ends short of 110 runs, the recorded runs are the test set (as D-172).
- **Primary comparisons**: full view, cut 120 s, sample 1; each of statistical,
  LLM Haiku 5.5 and LLM Opus 5.5 against the rule baseline, exact McNemar, Holm
  over all 6 tests together, alpha 0.05; paired bootstrap 95% CI of the
  difference (10,000 resamples, seed 0).
  1. Top-1 component on the fault runs pooled (80 planned).
  2. False alarm on the controls (30 planned; the restart decoy and the load
     spike count as controls): paired "top-1 is none"; a failed diagnosis is a
     false alarm. The difference is reported as a false alarm rate difference.
- Scoring rules: truth is the ground truth record (G11 is redis network_loss;
  G09 retriever misconfiguration; G15 gateway misconfiguration). A failed
  diagnosis (exception, API error, parse failure) counts as wrong. Random
  baseline descriptive; random-guess rates for 7 components (6 plus none) and 49
  pairs.
- **LLM jobs**, V2, topology v0.2, effort low, max_tokens 8000, structured
  output: Haiku standard API, sample 1 at 120 s on every run in both views; Haiku
  on the subset (seed `subset:35001`, 5 runs per condition, 65 runs) samples 2 and
  3 at 120 s and sample 1 at 15, 30 and 60 s (full view); Opus on every run,
  full view, 120 s, sample 1, through the Message Batches API (D-175). Batch items
  that fail are resubmitted once (D-060); a second failure counts as wrong.
- Descriptive: per condition, per control type, app-only view, secondary metrics
  (top-3, pairs), evidence cuts 15, 30, 60 s, time to diagnosis, run-to-run
  agreement (Haiku samples 1 to 3), cost, CPU steal.
- Cost estimate from the dev tuning (Haiku V2 mean 6,435 input tokens): Haiku 545
  calls about EUR 0.50; Opus 110 batch calls about EUR 2.5; total about EUR 3,
  project about EUR 5 of EUR 10.

### D-192 v0.2 test set is the first 84 runs (blocks 1 to 6)
- Owner, 2026-12-03, during the test recording, before any method ran on a v0.2
  test run. The owner wanted results sooner than the full batch allowed and chose
  to stop at a block boundary.
- The runner was stopped on purpose at 20:31:32Z, after run 84's result line and
  in the reset step of run 85, before anything was injected (TEST_COMPLETE-v02.md
  in docs/archive/REPORTS.md). Run 85's folder holds only its injector log; it
  was moved to `recordings/v02/test-aborted/` and is not part of the test set.
- The test set is the 84 runs of seed 35001, blocks 1 to 6 of the `--plan test`
  schedule: 6 runs per fault (G01, G03, G06, G07, G09, G10, G11, G12, G14, G15;
  60 fault runs) and 8 per control type (plain, load spike, restart decoy; 24
  controls). All 84 are ok and injection verified. Every block holds every
  condition once, so the counts are equal per fault and per control type.
- Runs 85 to 110 are not recorded and their seeds stay unused. No resume, no
  further test runs.
- D-191 applies unchanged, with these counts: the primary comparisons use 60
  fault runs and 24 controls; the Haiku subset (5 per condition, 65 runs) is
  drawn from these 84. The estimate becomes about 493 Haiku calls and 84 Opus
  batch calls, about EUR 2.5 in total.
- With 60 and 24 runs the tests have less power than planned (80 and 30); this
  is stated with the results.

### D-193 Markdown docs in docs/, CLAUDE.md in .claude/
- Owner, 2026-12-07: no Markdown files at the top of the repository; the docs go
  in one folder.
- README, PLAN, FAULTS, DECISIONS, RECORDING_FORMAT and V02_DESIGN moved to
  `docs/`. GitHub still shows `docs/README.md` on the repository's front page.
  Their links were rewritten for the new place. `pyproject.toml` (readme), the
  Dockerfile, the figure scripts' README path and the FAULTS test follow.
  Mentions such as "PLAN.md" in code comments name the document and stay as they
  are.
- CLAUDE.md moved to `.claude/CLAUDE.md`, the other place Claude Code reads it
  from at start-up. Alternative: `docs/CLAUDE.md`; not taken because Claude Code
  would read it only when working on a file in `docs/`, so the shared-server rule
  could be missed.
- PLAN's link to STAGE1.md was already broken before the move (the file is no
  longer in the repository); left as it is.
