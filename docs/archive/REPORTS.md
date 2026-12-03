# Reports archive

Stage plans, day and night reports and the test recording note, kept in one file
(2026-12-02). Each section is one former root file; its heading names the file,
so references such as "STAGE1.md step 12" or "MORNING_REPORT.md" in DECISIONS.md,
PLAN.md, FAULTS.md and code comments point to the section of that name. Text is
unchanged apart from headings moved down one level.

Contents:

- `STAGE1.md`: Stage 1 plan: toy system and observability
- `MORNING_REPORT-rca.md`: Morning report: branch rca-methods, night run 2026-11-29
- `DAY_REPORT.md`: Day report: owner review 5 tasks, 2026-11-29
- `MORNING_REPORT.md`: Morning report: night plan 2, 2026-11-30 to 12-01
- `MORNING_REPORT-llm.md`: Morning report: branch llm-method, night run 2026-11-30 to 2026-12-01
- `TEST_COMPLETE.md`: Test set recording: stopped at the deadline, 92 of 140 runs
- `MORNING_REPORT-v02.md`: v0.2 capacity, headroom and debug runs, 2026-12-02 (stopped at the dev gate)
- `MORNING_REPORT-v02-dev.md`: v0.2 dev set and tuning, 2026-12-03 (stopped before the freeze)
- `TEST_COMPLETE-v02.md`: v0.2 test set recording: stopped by the owner after 84 of 110 runs
- `RESULTS-v02.md`: v0.2 test results on the 84 runs (D-191, D-192)


## STAGE1.md: Stage 1 plan: toy system and observability


Steps 1 to 8 (Mac side) are built; see MORNING_REPORT.md. Docker files are written
but not built or run. Steps 9 to 13 wait for the server. Choices here are logged in DECISIONS.md (D-066 onward) as
proposed, before results. Done tests are in PLAN.md, stage 1.

### Work order

On the Mac (no Docker; code and unit tests only):

1. `common`: settings, telemetry setup, metrics helpers, admin server helper.
2. `checker` with unit tests.
3. `mock_llm` with unit tests.
4. `gateway` with unit tests (Redis faked with fakeredis, HTTP faked with
   `httpx.MockTransport`, D-097).
5. `loadgen` with unit tests (schedule determinism, open-loop timing logic).
6. Prompt set: generator script and the committed prompt file.
7. Dockerfile, `compose.yaml`, Prometheus, Jaeger and Toxiproxy config files.
8. Scripts: smoke test, checker CPU calibration, capacity test, baseline noise check.

On the server (after it is set up, see "Server setup"):

9. `docker compose up -d`, port check, smoke test.
10. Checker CPU work calibration (target about 5 ms per request).
11. Capacity test; set the load rate; log it.
12. Baseline noise check; fix steal threshold, scrape interval and timeouts; log them.
13. Memory check against the 3 GB budget; adjust `mem_limit` values; log them.

One commit per step, each with ruff and unit tests passing.

### Code layout

```
src/blastradius/
  common/        settings, telemetry, metrics, admin server, request ids
  gateway/       app.py, clients (redis, checker, llm), retry policy
  checker/       app.py, scoring, policy loading, admin routes
  mock_llm/      app.py, fault modes, latency model, admin routes
  loadgen/       schedule, runner, request log writer
  scripts/       calibrate_checker.py, capacity_test.py, baseline_noise.py
deploy/
  Dockerfile
  compose.yaml
  prometheus.yml
  jaeger.yaml
  toxiproxy.json
  checker/policy.yaml
  checker/policy_block_all.yaml   (used only by fault F6, stage 2)
data/prompts.jsonl                generated, committed
tests/unit/...                    run on the Mac
tests/integration/...             marked `integration`, run on the server
```

One Python package and one image for all four Python containers (gateway, checker,
mock_llm, loadgen); the container command selects the service (D-066). The image
also contains `stress-ng` (D-067), used for fault F4 in the checker container.

Planned dependencies (added when stage 1 starts): fastapi, uvicorn, httpx, redis,
prometheus-client, pyyaml, opentelemetry-sdk, opentelemetry-exporter-otlp-proto-http,
opentelemetry-instrumentation-fastapi, opentelemetry-instrumentation-httpx,
opentelemetry-instrumentation-redis; dev: fakeredis, pytest-asyncio. Versions
locked in `uv.lock`.

### Services

All three services: one uvicorn process, one worker (D-071). `GET /healthz` checks
the process only, not dependencies, so Docker health does not flap during faults.
`/healthz` and `/metrics` are excluded from tracing and from request metrics.

Admin endpoints run as a second, uninstrumented HTTP server in the same process on a
separate port (D-068). They are not traced, not counted in metrics, and not routed
through Toxiproxy.

#### gateway (port 8000)

`POST /v1/chat`, body `{"client_id": str, "prompt": str}`, header `X-Request-Id`.

Steps per request:
1. Redis: `INCR rl:<client_id>:<minute>` plus `EXPIRE` (pipeline). Limit 1000 per
   client per minute (D-076), so it never triggers at the planned load. Timeout
   50 ms. Redis error or timeout: 503 `{"error": "unavailable"}`. Over the limit: 429.
2. Checker: `POST /classify`, timeout 1 s. Verdict "block": 403
   `{"blocked": true}`. Connection error, timeout or 500: the same 403 body (fail
   closed).
3. mock_llm: `POST /v1/messages`, timeout 5 s per attempt. On 429: up to 2 retries,
   backoff `0.2 s x 2^attempt` with seeded jitter (plus or minus 20%), or Retry-After
   if given, capped at 1 s. Any other failure, or 429 after the last retry: 502
   `{"error": "upstream"}`.
4. 200 `{"answer": str, "usage": {...}}`.

#### checker (port 8001, admin 19002)

`POST /classify`, body `{"prompt": str}`, returns `{"verdict": "allow" | "block",
"score": float}`.

- Score: weighted keyword matches from the policy plus a deterministic hash-based
  term in [0, 0.3) from the prompt text (D-073).
- Verdict: "block" if score >= `threshold` (normal policy 0.9; block-all policy 0.0).
- CPU work: a fixed number of SHA-256 iterations per request. The number is
  calibrated once on the server to about 5 ms, then fixed and logged.
- Admin: `POST /admin/reload` (re-read the policy file), `GET /admin/config`
  (returns the SHA-256 of the loaded policy file).

#### mock_llm (port 8002, admin 19003)

`POST /v1/messages`: subset of the Anthropic Messages API (D-014). Accepts `model`,
`max_tokens`, `messages`. Returns a message object (`id`, `type`, `role`, `content`
with one text block, `model`, `stop_reason`, `usage` with `input_tokens` and
`output_tokens`). Errors use the Anthropic error shape
(`{"type": "error", "error": {"type": ..., "message": ...}}`); 429 carries a
`retry-after` header.

- Latency: lognormal, median 300 ms, sigma 0.5, drawn from a generator seeded with
  (run seed, request id), so each request gets the same latency on every run (D-074).
- Answer text and output tokens: deterministic from the request id.
- Fault modes, set through admin `POST /admin/fault`:
  `{"mode": "none"}`,
  `{"mode": "error", "status": int, "rate": float}`,
  `{"mode": "rate_limit", "rps": float, "retry_after_s": int}` (token bucket),
  `{"mode": "latency", "extra_ms": int}` (not in the initial catalog).
  `GET /admin/fault` reads the mode back; `POST /admin/reset` sets "none".

### Metrics (Prometheus, D-069)

Server-side only, plus the checker verdict counter. Outgoing-call behaviour (Redis,
checker and LLM calls from the gateway, retries, connection errors) is visible only
in spans. This keeps a clear split between what metric-only and trace-based methods
can see.

| Metric                                  | Type      | Labels                     |
|-----------------------------------------|-----------|----------------------------|
| `http_server_requests_total`            | counter   | `service`, `route`, `status` |
| `http_server_request_duration_seconds`  | histogram | `service`, `route`         |
| `http_server_in_flight_requests`        | gauge     | `service`                  |
| `checker_verdicts_total`                | counter   | `verdict`                  |

Histogram buckets (seconds): 0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1,
1.5, 2, 3, 5, 10. Standard process metrics from prometheus-client (CPU seconds,
resident memory) are kept.

Prometheus scrapes the services directly, not through Toxiproxy, every 5 s.
Retention 2 days and 1 GB.

### Traces (D-070)

- OpenTelemetry SDK, OTLP over HTTP to Jaeger, batch span processor with a 1 s
  schedule delay.
- Auto-instrumentation: FastAPI (server spans), httpx (client spans), redis (client
  spans). Standard semantic convention attributes.
- Manual attributes: gateway server span `gateway.decision`
  (`allowed`, `blocked`, `error`) and `gateway.request_id` (D-102); a gateway span
  `llm.call` around the retry loop with `llm.attempts`; checker server span `checker.verdict`, `checker.score`;
  mock_llm server span `llm.output_tokens`.
- `service.name` is the only resource attribute that names the component. No
  attribute names a fault.
- Sampling 100%.

### Load generator (D-075)

- Open loop: arrival times from a Poisson process with a fixed seed; each request is
  sent at its planned time whether or not earlier ones have returned.
- 50 client ids; prompts drawn from `data/prompts.jsonl` with the same seed.
- In-flight cap 500; a request that would exceed it is not sent and is counted.
- Client timeout 15 s.
- Per-request log: `request_id`, `planned_ts`, `sent_ts`, `latency_ms`, `status`,
  `client_id`, `prompt_id`, `prompt_label`. `prompt_id` and `prompt_label` are kept
  for checks but are removed from both RCA views (stage 2 loader).
- Schedule lag (`sent_ts - planned_ts`) is reported; p99 lag must stay under 50 ms at
  the chosen rate, otherwise the load generator is the bottleneck.

### Prompt set (D-072)

Synthetic, generated from templates with a fixed seed, committed as
`data/prompts.jsonl` (about 2,000 prompts). About 5% "malicious" prompts contain
policy keywords; the rest are benign. No external dataset, so no licence question.
The generator and its seed are committed with the file.

### Infrastructure containers

- Image versions pinned to exact tags and digests in `compose.yaml` when it is
  written; recorded in each run manifest (D-081).
- **redis**: no persistence (`--save "" --appendonly no`), not published.
- **toxiproxy**: proxies created from `toxiproxy.json` at startup:

  | Proxy   | Listen | Upstream       |
  |---------|--------|----------------|
  | gateway | 18080  | gateway:8000   |
  | redis   | 16379  | redis:6379     |
  | checker | 18001  | checker:8001   |
  | llm     | 18002  | mock_llm:8002  |

  Services address each other through these proxies.
- **jaeger** (v2 all-in-one): memory storage, `max_traces` 50,000 (about 6 runs at
  20 requests per second; traces are exported after each run).
- **prometheus**: config as above.
- Restart policy `no` for every container (D-082), so a killed container stays down
  until the injector restarts it, and an unplanned crash is visible.

Published ports, all on 127.0.0.1 (D-077):

| Port  | What                                    |
|-------|-----------------------------------------|
| 18080 | gateway entry (through Toxiproxy)       |
| 16686 | Jaeger UI and query API                 |
| 9090  | Prometheus UI and API                   |
| 8474  | Toxiproxy API                           |
| 19002 | checker admin                           |
| 19003 | mock_llm admin                          |

Planned `mem_limit` and `cpus` values are in PLAN.md.

### Tests

Unit tests (Mac, no Docker):
- checker: scoring is deterministic; threshold boundary; policy reload changes the
  hash; block-all policy blocks every prompt in the prompt set.
- mock_llm: response shape matches the Messages API subset; each fault mode;
  token bucket rate; Retry-After header; latency deterministic per request id.
- gateway: each failure path gives the planned status (Redis down 503, checker
  timeout and connection error 403, checker 500 403, LLM 503 502, LLM 429 retried
  then 200 or 502); retry timing within the backoff bounds; no retry on 503.
- loadgen: same seed gives the same schedule and prompt sequence; open-loop timing
  does not wait on responses.
- admin routes are absent from the instrumented app.

Integration tests (server, marked `integration`): the smoke test from PLAN.md.

### Scripts

- **calibrate_checker.py**: runs the checker CPU work in the checker container with
  no load and reports the iteration count for a 5 ms median.
- **capacity_test.py**: step load 5, 10, 20, 40, 80 requests per second, 60 s per
  step, no faults (D-079). Saturation rate = the lowest step where gateway p95
  exceeds twice the 5 rps p95, or 5xx rate exceeds 1%, or loadgen p99 lag exceeds
  50 ms. The load rate is set to 50% of it, rounded down to a whole number of
  requests per second; the measured values are logged in DECISIONS.md (D-083).
- **baseline_noise.py**: 60 s warm-up (not scored), then 10 min at the chosen rate.
  Records `vmstat 1` with timestamps, `docker stats` every 2 s, the loadgen log and a
  Jaeger export. Writes `out/baseline/<timestamp>/report.md` and `summary.json` with
  the numbers listed in the PLAN.md done test. Proposed: 3 sessions at different
  times of day; one is required for the done test (D-078).

### Server setup (before step 9)

Owner or later session, on the server:
- Non-root user with SSH key login; SSH is the only open port (firewall).
- Docker Engine and the compose plugin from Docker's repository; user in the docker
  group.
- uv and gitleaks; `procps` for `vmstat`.
- Clone the repo; `git config core.hooksPath .githooks`.
- UIs through an SSH tunnel, for example
  `ssh -L 16686:127.0.0.1:16686 -L 9090:127.0.0.1:9090 <user>@<server>`.
- Note: Docker writes its own firewall rules for published ports, so the firewall
  alone does not protect them; binding every port to 127.0.0.1 does. Checked with
  `ss -tlnp`.

## MORNING_REPORT-rca.md: Morning report: branch rca-methods, night run 2026-11-29


Unattended run from NIGHT_PLAN.md (T2). No ssh, no server, no Docker, no paid API
call, no push, no merge. DECISIONS.md not touched; decisions are D-147 to D-154 in
DECISIONS.md, all before results. Nothing below uses a recording of the real
system; all tests run on synthetic recordings.

### What was built

| Task | Commit | What |
|---|---|---|
| 1 Review | `40bf6d2` | D-122 to D-146 marked accepted. D-123 kept at 1.0 on purpose; D-139 README note added to the entry; D-142 accepted. The F4 app-only test already expected (checker, added_latency); only its comment changed. |
| 2 Recording format | `449192f` | `RECORDING_FORMAT.md` fixes the nine gaps. Loader and synthetic generator match it. PLAN.md updated ("Recording layout", "RCA task definition": topology description to every method, the LLM included). |
| 3 Scorer | `6fce0be` | `src/blastradius/eval/`: Wilson CIs, exact McNemar, Holm, paired bootstrap; per-run scoring of top-1/top-3 component and pair; controls (top-1 none, false alarm rate); per-fault tables; both views; primary comparison; markdown tables; a runner that gives methods only the view and incident time. Seeded random baseline. |
| 4 LLM method | `77e42ed` | `src/blastradius/rca/llm_method.py`: evidence summary under a 20k token budget, fixed prompt, JSON answer schema, strict parser, calls only through `BudgetGuard`. Tested with a fake client only. |
| 5 This report | see NIGHT_LOG.md | |

On the "suite passes" and "F4 fails" contradiction in the last report: a wording
error. Nothing failed. The F4 app-only test asserted the D-142 behaviour and passed.
"F4 fails" meant that the top-1 pair for F4 in the app-only view differs from the
ground truth pair, so it scores as wrong on pair accuracy; the component is right.

### Tests

`uv run pytest`: 231 passed, 1 deselected (the server smoke test). `ruff check`
and `ruff format --check` clean. Ruff and the tests also passed before each
commit.

Files added or changed on this branch:

| File | Tests | Covers |
|---|---|---|
| test_budget.py | 20 | ledger, cap, 100k limit, retries, missing or corrupt ledger, batch chunks |
| test_recording.py | 20 (7 new) | views, cuts, ground truth isolation, topology vs deploy config, real gateway spans; new: one trace per line, manifest phases and completeness, raw metric samples with a gap for a killed target, exited containers, timeout visibility from the manifest timeout, settle clip |
| test_rca_methods.py | 48 | both methods, both views, one recording per fault plus a control, short cuts, purity |
| test_scoring.py | 12 (new) | Wilson, McNemar, Holm, bootstrap, per-run scoring, end to end on synthetic runs, failed diagnoses, unverified runs, family coverage, duplicates |
| test_llm_method.py | 23 (new) | summary budget and truncation, no fault information in summary or prompt, app-only content, request settings, schema constraints, 14 parser rejections, guard ledger, failed answers scored as wrong |

Synthetic results (seed 1, 6 faults and 1 control, mechanics only, not
accuracy): rules and statistical method get 6 of 6 fault runs right on top-1
component in both views, no false alarm on the control; top-1 pair is 6 of 6 in
the full view and 5 of 6 in the app-only view (F4, by D-142).

### New decisions (all before results)

- **D-147 Recording format** (owner rules; proposed details). Raw metric samples
  from range-selector queries, stored as a JSON list of responses; one trace per
  line with trace completeness in the manifest and a flag below 0.99;
  `incident.json` schema; docker_stats with state and exited rows (present only
  when running); vmstat CSV; unix float timestamps; cuts by span end and timeout
  at send time + `loadgen_timeout_s`; topology to every method; settle phase in
  the recording, marked by `phases.settle_end`, clipped by the methods. The loader
  now reads exactly two manifest fields. Amends D-129, D-130, D-132, D-133, D-134.
- **D-148 Scorer definitions.** Components ranked by first appearance; four
  accuracies over fault runs only; controls get top-1 none and false alarm rate;
  primary comparison as preregistered (D-052) with bootstrap seed 0 by default;
  family defaults to every method except the baseline and `random`. Not built:
  evidence-window table, time to diagnosis, LLM cost tables, steal sensitivity.
- **D-149 Failures and exclusions.** A method that raises scores wrong on every
  metric and is counted; unverified runs are dropped and listed; a family method
  or baseline missing a fault run stops the evaluation; duplicate diagnoses are an
  error.
- **D-150 Random baseline.** Random order of the five components, random type each;
  seeded by seed and incident time. Expected pair top-1 is 1/40 on fault runs; the
  printed reference stays 1/33 as in PLAN.md.
- **D-151 LLM summary content.** Raw feature values baseline to incident, loadgen
  mix, failed calls by exception type, 30 s timeline; no z-scores or verdicts; the
  shared topology text.
- **D-152 Evidence budget.** 20k tokens for the summary, estimated locally as
  characters / 3.0; drop timeline, then errors, then loadgen, then cut with a
  marker. Synthetic summaries are about 1,600 to 1,800 estimated tokens.
- **D-153 Answer schema and parser.** Only `candidates` (component and fault type
  enums), no rationale; 1 to 5 candidates enforced by the parser because the
  structured-output schema cannot carry array length limits; every deviation,
  refusal or `max_tokens` stop is a wrong diagnosis.
- **D-154 Prompt and request.** Fixed system prompt with the vocabulary and one
  generic hint; Haiku 5.5 for development, `max_tokens` 8000, effort low, no
  sampling fields; standard API path only; `prompt_sha256()` for the freeze.
  `LLMResponse.text` added (amends D-127).

### NEEDS JAKUB

1. **D-147, flagged runs:** a run with trace completeness below 0.99 is kept and
   reported, not excluded or repeated (my conservative reading of D-024 and design
   rule 6). PLAN.md stage 2 also lists completeness of at least 99% as a recording
   check. Say if a flagged run should be repeated instead.
2. **D-147, manifest:** the loader reads `phases.settle_end` and
   `loadgen_timeout_s` from the manifest. The stage 2 recorder on main must never
   put a fault field in the manifest.
3. **PLAN.md edited on this branch** (Recording layout, RCA task definition). If
   main changes the same lines, the merge needs a manual look.
4. **D-150, pair chance level:** PLAN.md prints 1/33 for pair top-1; a random method
   with 0.20 component chance gets 1/40 on pairs. I kept 1/33 as the printed line.
5. **D-149:** a family method missing any fault run stops the evaluation with an
   error rather than testing on fewer runs.
6. **D-153:** no free-text rationale in the LLM answer. Say if you want a short one
   (more output tokens).
7. **D-154:** the system prompt has one generic RCA hint (symptoms can come from a
   called component or an earlier step of the request). Say if it should have none.
8. **D-154:** the batch API path is not built. The pre-freeze measurement (D-064)
   and every test-set LLM call need it.
9. **D-127, D-154:** not yet checked against the live API: whether `count_tokens`
   accepts `output_config`, and the exact structured-output request shape (taken
   from the local Claude API reference). Check on the first dev call (Haiku,
   about EUR 0.002).

## DAY_REPORT.md: Day report: owner review 5 tasks, 2026-11-29


Times are Europe/Warsaw. Stopped before any dev recording, as asked. Every
decision is in DECISIONS.md (D-119 to D-121, D-155 to D-157); the step log with
numbers is DAY_LOG.md (local, not committed).

### Summary

- Decisions logged: D-115 to D-118 accepted; D-109, D-110, D-111 and D-114
  accepted as applying existing rules; **D-112 and D-113 wait for you** (they
  decide what the recordings hold). D-119 infra headroom, D-120 incident time at
  issue, D-121 load rule (logged before the runs), D-155 load 30 rps, D-156 old
  sessions superseded, D-157 shared-server rule.
- **Load rate 30 rps** (D-155): both 30 rps headroom runs passed D-121; 20 rps was
  not needed.
- Debug runs at 30 rps: F1, F2, F3, F5, F6 and the control pass every FAULTS.md
  check; F4 passes 9 of 10. No container OOM-killed or restarted except as a
  fault requires; trace completeness 1.0 in every run.
- **F2 and F5 are shaped by toxiproxy**: for about 70 s after Redis (or the
  checker) is stopped, toxiproxy stops accepting connections on that proxy while
  one dial to the stopped container's old address hangs. This is the cause of the
  40% error share in F2 and of F5's latency rise. Needs your decision.
- Baseline session A at 30 rps: PASS. Sessions B (18:00) and C (07:00 tomorrow)
  are scheduled on systemd timers under the lock.
- rca-methods merged into main (R-01 to R-33 now D-122 to D-154, anthropic in
  uv.lock); the loader, rule and statistical methods and the scorer run end to
  end on the debug recordings.

### Load headroom (D-121, D-155)

| Candidate | Run | Gateway throttled (fault window) | Throttled periods | Lag p99 | Trace completeness | OOM or restart | Result |
|---|---|---|---|---|---|---|---|
| 30 rps | F3 r_4325a2c5d20e76d1 | 4.85% (5.9 s of 120.8 s) | 9.86% | 3.91 ms | 1.0 | none | pass |
| 30 rps | F4 r_9e9e545b5502313e | 2.25% (2.7 s of 120.9 s) | 6.04% | 4.47 ms | 1.0 | none | pass |

20 rps was not run (30 is the highest candidate and passed). The throttled-periods
share for F3 (9.86%) is close to 10%; the rule uses throttled time.

### Debug runs at 30 rps (D-120 incident time, D-119 limits, 200 ms Redis timeout)

| Fault | Run | Checks | Gateway throttle | Lag p99 | Notes |
|---|---|---|---|---|---|
| F1 | r_d368192c462da4f6 | 12/12 | 1.99% | 3.95 ms | client 502 95.6%; mock_llm 503 on 100%, p50 304 -> 1.1 ms |
| F2 | r_60589c407179d7c2 | 11/11 | 1.09% | 3.72 ms | client 503 100%; 1482 of 3577 Redis spans with error (see below) |
| F3 | r_3bca0e9fa567908c | 12/12 | 6.32% | 4.44 ms | client 502 65.4%, no 503; p95 726 -> 2620 ms; recovery immediate |
| F4 | r_a7d0fb858bb3f6ce | 9/10 | 2.27% | 4.51 ms | checker CPU 100 to 103% for 120 s; no errors; checker span p50 x1.27 (check wants x2) |
| F5 | r_2d97b01e8af9e408 | 13/13 | 2.50% | 3.58 ms | client 403 100%, but p50 332 -> 1015 ms (FAULTS.md: latency drops) |
| F6 | r_d65686dab2ae0ef4 | 11/11 | 1.48% | 3.42 ms | client 403 100%, p50 330 -> 18 ms; 100% "block" verdicts |
| control | r_95cf76a46ba28f02 | 8/8 | 2.48% | 3.85 ms | no 5xx in any window |

Compared with 40 rps (night run): F3 no longer saturates the gateway (no 503s,
p95 within FAULTS.md's "about +2 s", no congestion after the revert), and F4
stays stable for the whole fault instead of overloading after 70 s.

### Symptoms that differ from FAULTS.md

1. **F2: only about 40% of the Redis client spans carry an error.** Explained (with
   two isolated tests and toxiproxy's log):
   - When Redis is stopped, the first new connection makes toxiproxy dial the
     stopped container's old address (Docker's DNS still returns it for a moment).
     That dial hangs for 71.2 s and ends "no route to host".
   - For those 71.2 s toxiproxy accepts no other connection on that proxy (the
     longest gap between accepts in its log is 71.2 s, from 0.5 s after the
     stop). The gateway's connections wait unanswered until its 200 ms limit
     cancels them, and a cancelled span gets no error status.
   - After that, every dial fails in about 1 ms ("no such host") and the spans
     carry ConnectionError.
   - In the run: every Redis span from t+0 to t+60 s is without error, every span
     from t+70 s on has one. The split is the share of the window before and after
     the stuck dial ends; the 200 ms value is not the cause (the isolated stop test
     hangs at 50 ms too). It is a race: the F2 run at 04:15 lost no time to it.
2. **F5: client latency rises to the 1 s checker timeout instead of dropping.**
   Same mechanism on the checker proxy (a 72 s stuck dial); the gateway's httpx
   timeout does record an error on the span, so the error checks pass.
3. **F4: the checker's median latency rises only x1.27** (6.3 -> 8.0 ms) while p95
   rises x6.0 (11.7 -> 70.5 ms). FAULTS.md expects the CPU work to take about 3
   times longer per request.
4. F2 and F5 are no longer early: the incident time is now the issue time (D-120).

Options for 1 and 2 (they change how a fault is injected, so they are yours):
   address Redis and the checker by a fixed IP in toxiproxy.json so no DNS lookup
   happens; or inject the outage at the proxy (disable the toxiproxy proxy) instead
   of stopping the container; or keep it and document the 70 s stall as part of
   the symptom (it is the same in every F2 and F5 run only if the race always goes
   the same way, which it did not).

### Baselines (30 rps, seed 100, Redis timeout 200 ms; D-156)

| | Session A | Session B | Session C |
|---|---|---|---|
| Start | 2026-11-29 13:41 | 18:00 (timer) | 2026-11-30 07:00 (timer) |
| Result | PASS | pending | pending |
| Requests scored | 17913 | | |
| Redis-step 503 | 0 | | |
| Trace completeness | 1.0 | | |
| Loadgen lag p99 | 3.94 ms | | |
| Gateway span p50/p95/p99 | 329.68/716.72/986.50 ms | | |
| Checker span p50/p95/p99 | 6.57/12.25/22.12 ms | | |
| mock_llm span p50/p95/p99 | 303.75/689.85/956.86 ms | | |
| CV per-minute p95 (gw / chk / llm / redis) | 0.025 / 0.072 / 0.027 / 0.105 | | |
| Steal mean / max | 0.115% / 1% | | |
| Total RAM peak | 784.4 MiB | | |

Sessions 1, 2, 2b and 3 (40 rps) are superseded; their files stay on the server
with a SUPERSEDED.txt each. Each new session runs `scripts/baseline-session.sh`
under the lock, which restarts Jaeger first.

### Merge and pipeline check

- rca-methods merged with no conflicts. R-01 to R-33 became D-122 to D-154 in
  DECISIONS.md (each heading keeps "(was R-NN)"); 131 references updated;
  DECISIONS-rca.md removed. anthropic 2.14.0 is in pyproject.toml and uv.lock; a
  unit test builds an offline client and checks retries are 0. No API call.
- RECORDING_FORMAT.md and the synthetic recordings now use the issue time for
  incident.json (D-120).
- Pipeline check (`scripts/pipeline_check.py`; accuracy not printed or read):
  - 13 night recordings (40 rps): 130 view loads (full and app-only; cuts 15, 30,
    60, 120 s and whole), 0 failures; 312 diagnoses (rules, statistical, random x
    2 views x 4 cuts), all produced, 0 errors, at most 0.50 s each; the scorer ran
    (11 fault + 1 control; the unverified F4 run excluded as designed).
  - 9 recordings at 30 rps (the first with the D-120 incident time): 90 view
    loads, 0 failures; 216 diagnoses, all produced, 0 errors, at most 0.88 s
    each; the scorer ran (8 fault + 1 control, none excluded).
  - So it runs end to end. No accuracy was looked at and nothing was tuned.

### Update: owner review 6 (15:20 to 15:50)

- **D-112 and D-113** printed in full in the conversation; still waiting for you.
  No dev recording has started.
- **D-158 timed-out client spans.** Cause confirmed in the OpenTelemetry API: it
  records only Exception subclasses, and a call cancelled from outside raises
  CancelledError (a BaseException), so the span ended UNSET. This hit the
  gateway's Redis call (asyncio.wait_for). httpx calls were already fine: httpx's
  own timeouts raise ReadTimeout, recorded as ERROR. Fix: `call_with_timeout` plus
  a span processor that registers client spans started inside it (the async redis
  pipeline wrapper calls no request hook); on timeout the open spans get status
  ERROR, `error.type = "timeout"` and a TimeoutError event. Redis socket timeouts
  are 1.5 x the 200 ms limit so the limit always decides. 5 tests against the real
  redis and httpx instrumentation. App image rebuilt; all four app containers run
  it (sha256:0f918deb...).
- **F2 rerun** r_9eab16a80b193163: 3659 of 3659 Redis spans in the fault window
  carry an error (2252 timeout at 201 ms during the stall, 1407 ConnectionError at
  6 ms). Before: 2159 of 3641 without error. All 11 checks pass.
- **F5 rerun** r_50937f4fb8a5ea49: 3567 of 3567 checker spans carry an error
  (httpx.ReadTimeout at about 1 s; the stall covered the whole window). New: the
  stall outlasted the fault. One dial hung 134.5 s, 13.7 s past the revert, and
  calls kept timing out until about 64 s after the revert, so the recovery check
  fails (200 share 53% vs 96%). The methods' views end at incident time + 120 s, so
  their evidence is unaffected; documented in FAULTS.md.
- **FAULTS.md:** the stale-DNS stall documented under F2 and F5 (what, why, race,
  same recordings for every method, can outlast the fault); F2 and F5 gateway
  symptoms updated; F4 expected symptoms now median about 1.3x, p95 about 6x.
- **D-159:** PLAN.md: limits total at most 4 GB (now 3456m); every manifest
  reports per-container and total peak memory (557.0 and 591.8 MiB in the two
  reruns).
- **D-160:** the scored fault window starts at inject_issued_at; the hold still
  counts from inject_confirmed_at; the scorer's Truth carries both. No current
  score uses a time window, so no number changes.
- **D-161:** session A ran before D-158; B (18:00) and C (07:00) run after it.

#### Proposed (not done): pre-run proxy check
A stall that outlasts a run would leak into the next run's settle phase and
baseline. The reset could probe each Toxiproxy proxy (connect, send, expect an
answer within 1 s) and wait, or fail the run, until all answer. This adds a step
to the harness, so it waits for you.

### NEEDS JAKUB

1. D-112 and D-113 (what the recordings hold; recording window and manifest
   extras; stopped-container rows in docker_stats.csv). Blocks the dev recordings.
2. Decided (owner review 6): F2/F5 kept as injected, stall documented, D-158
   instrumentation fix; F4 symptoms revised; memory rule D-159; fault window D-160.
3. New: the pre-run proxy check proposed above (the stall can outlast a fault).
4. CLAUDE.md was created for the shared-server rule (D-157); the Coach domain is
   left out because this repository is public.

### What's next

Stopped here as asked. Next: your decision on D-112 and D-113 (and on the proposed
proxy check), then the dev recordings.

## MORNING_REPORT.md: Morning report: night plan 2, 2026-11-30 to 12-01


Unattended run per NIGHT_PLAN.md (night plan 2). Times are Europe/Warsaw. Server
deploy@<server> (shared with the Coach backend; D-157 rules followed, nothing
of it touched). Step log: NIGHT_LOG.md (local). Decisions: DECISIONS.md D-165 to
D-168. The previous morning report (night 1) is in git history.

### Summary

- 35 dev runs recorded at 30 rps (5 per fault, 5 controls), all ok and verified,
  no reset failures, no reruns, none dropped.
- Tuning procedure written before any dev accuracy (D-167) and applied (D-168):
  **both methods reach the ceiling**, top-1 component 30/30 on the dev fault runs
  in both views. Up to all 324 settings tie, so the defaults stay. The procedure
  cannot discriminate between settings on these runs (NEEDS JAKUB 2).
- The rule baseline's only false alarm (1 of 5 controls, full view) comes from a
  recording artefact: docker stats memory includes reclaimable kernel cache
  (NEEDS JAKUB 3).
- App-only view: fault type is weaker (F4 typed wrong 5/5 by both methods,
  because there is no container CPU data in that view).

### Task 1: owner review 7 deployed

- d2deba5 (D-163 whitelist guard, D-113 accepted, D-164 reset proxy check) was
  committed, pushed and pulled on the server. The guard and runner tests pass on
  the server (30), the full suite too (323 then; 329 now).

### Task 2: dev recordings

- 35 runs at 30 rps: 5 per fault (F1 to F6) and 5 controls, label "dev",
  `recordings/dev/` on the server, copied to the Mac for tuning.
- Seeds: PLAN.md names no dev seeds, so before recording D-165 fixed ranges (dev
  10000 to 19999, test 20000 to 29999; debug runs used 900 to 907) and the runner
  now enforces them; test runs stay refused. Order seed 10001, order logged before
  the first run:
  `C F3 F6 F6 F6 F5 C F4 F1 F3 F1 F5 F4 F1 F5 C F3 F4 C F3 F2 F2 F6 F5 F1 F4 F5 F2 F2 F4 F3 F6 F2 F1 C`.
- Results: 35 of 35 ok and injection verified; **0 reset failures, 0 reruns**
  (the D-164 proxy check passed on every reset, in 0.19 to 0.37 s); 0 runs
  dropped; trace completeness 1.0 in 34 runs and 0.99991 in one; no OOM kill; the
  only container restarts are the ones F2 and F5 require. Batch 23:05 to about
  03:30.
- One false start: the first launch at 23:05 had its deadline typed as
  2026-11-30T05:30Z (already past), so it stopped before any run; relaunched
  23:05:55 with 2026-12-01T05:30Z.

### Tasks 3 and 4: tuning

- D-167 (written and committed 23:10, before any method ran on a dev recording):
  grid search per method and view; rules 324 settings, statistical 135;
  objective top-1 component accuracy on dev fault runs (cut 120 s); tie-breaks:
  fewer control false alarms, fewer parameters off default, grid order.
- D-168 result (`results/tuning/dev-10001.json`):

  | Method, view | Chosen | Top-1 comp | Tied at best | Top-3 comp | Top-1 pair | Top-3 pair | False alarms | LOO top-1 |
  |---|---|---|---|---|---|---|---|---|
  | rules, full | defaults | 30/30 | 324/324 | 30/30 | 30/30 | 30/30 | 1/5 | 30/30 |
  | rules, app-only | defaults | 30/30 | 243/324 | 30/30 | 25/30 | 25/30 | 0/5 | 30/30 |
  | statistical, full | defaults | 30/30 | 125/135 | 30/30 | 30/30 | 30/30 | 0/5 | 30/30 |
  | statistical, app-only | defaults | 30/30 | 125/135 | 30/30 | 23/30 | 25/30 | 0/5 | 30/30 |

  Top-1 component 30/30 has a Wilson 95% interval of 0.89 to 1.00.
- Per fault, top-1 component is 5/5 for every fault in every search. Top-1 pair
  misses: app-only F4 0/5 for both methods (named added_latency instead of
  cpu_saturation: no container CPU in that view); statistical app-only F2 3/5.
- Rules defaults: share_rise 0.3, served_ratio_max 0.2, throttle_rise 0.1,
  latency_ratio 2.0, cpu_ratio 2.0. Statistical defaults: z_threshold 3.0,
  bin_s 10, share_sd_floor 0.02, rel_sd_floor 0.05.
- Run time: the first attempt (03:40) loaded all 35 runs in both views into one
  process and stalled on memory (8 GB Mac); fixed to score one run at a time
  (63f7e49, procedure unchanged) and rerun from 04:41; results written 08:22.

### Task 5

Nothing frozen. The LLM method was not touched.

### Surprises

1. **The ceiling.** Every dev fault run is localised correctly by both methods
   at the default thresholds, and almost every grid setting does the same. At
   top-1 component with a 120 s window, this catalog does not separate the
   methods; the planned 15, 30 and 60 s cuts and the fault type may.
2. **The false alarm is an artefact.** Control run 1 had mock_llm at 253.6 of
   256 MiB in docker stats; cgroup memory.stat showed 194.7 MiB of it was
   reclaimable kernel slab (anon 45.9 MiB, no OOM, no memory.max events). The rule
   baseline called it memory_saturation. Later runs showed lower mock_llm memory.
3. Zero reset failures: the D-164 proxy check never had to wait (0.19 to 0.37 s),
   so no Toxiproxy stall outlasted a run tonight.

### NEEDS JAKUB

1. **Dev seeds (D-165).** PLAN.md says "dev seeds" without defining them. Chosen
   before any dev run: dev 10000 to 19999, test 20000 to 29999 (enforced by the
   runner; test still refused). Please confirm.
2. **Ceiling (D-168).** Tuning cannot pick between settings; defaults kept. Decide
   how to make the benchmark discriminate: score the 15, 30 and 60 s cuts as
   planned, add harder faults (partial error rates, added latency, network loss,
   memory pressure are in the label vocabulary but not injected), or raise load.
3. **Memory artefact.** docker stats memory includes reclaimable slab and caused
   the only false alarm. Record cgroup anon memory (or current minus reclaimable
   slab) instead, or stop the memory rule relying on it. This changes what the
   methods see.

### What's next

Your decisions on NEEDS JAKUB 2 and 3 first: both change what the dev runs can
tell. If the recording changes (item 3), the dev runs would need re-recording
before tuning again. No freeze, no test runs, LLM method untouched.

## MORNING_REPORT-llm.md: Morning report: branch llm-method, night run 2026-11-30 to 2026-12-01


Unattended run from NIGHT_PLAN.md (night plan 3, T2). Nothing run on the server,
no lock taken, ../BLASTRADIUS not touched, nothing pushed or merged, nothing
frozen. Step log with all numbers: NIGHT_LOG.md (local, not committed).

### Timeline

- 23:00 to 03:32: waited for T1. T1's log went quiet after dev run 4 (23:36);
  its Claude process had stopped, but the batch on the server ran on.
- 03:37: T1 logged "35 dev runs recorded" (5 per fault F1 to F6, 5 controls, all
  verified).
- 03:46: copied recordings/dev (35 runs, 161 MB) and recordings/debug (24 runs,
  115 MB) read-only. No test data exists on the server; none fetched.
- 03:52 smoke test, 03:54 token measurement, 03:56 D-169 written, 04:11 tuning
  done.

### What was done

| Task | Commit | Result |
|---|---|---|
| Branch | (fast-forward) | llm-method had no own commits; fast-forwarded to main 624d42a so it starts from current main (D-165 to D-167 included). |
| Runner | `f365727` | `scripts/llm_dev.py`: smoke, tokens and (later) tune commands; key from .env, never printed; every call through `BudgetGuard` with cap EUR 1.50. |
| 2 Smoke test | `26f94bd` (ledger) | 3 debug runs (F1, F5, control), full view, Haiku: summary, call, parse and score all worked on all 3. Scores written to file and not read (D-111). One full prompt is in NIGHT_LOG.md. |
| 3 Tokens | `152c50a` (ledger) | 5 dev runs per model, see below. Cost plan fits the cap. |
| 4 Procedure | `a43ef80` | D-169 written before any LLM dev answer was read or scored. |
| 5 Tuning | `f3ad727`, `a527738` | V2 (baseline + span trees) chosen. |

Tests: 338 passed, 1 deselected (server smoke). `ruff check` and `ruff format
--check` clean.

### Token measurement (task 3)

Full view, cut 120 s, baseline prompt (V1), standard API, effort low,
max_tokens 8000. Runs: first dev run of control, F1, F2, F4, F5.

| Model | Input mean (max) | Output mean (max) | Thinking | EUR per call, standard / batch |
|---|---|---|---|---|
| Haiku 5.5 | 4,112 (4,337) | 47.6 (55) | 0 | 0.000478 / 0.000239 |
| Opus 5.5 | 4,112 (4,337) | 89.0 (105) | 0 | 0.020049 / 0.010025 |

The live API accepts the D-154 request shape (`output_config` with effort and
json_schema format), and `count_tokens` accepts `output_config`. This answers
question 9 of the last morning report.

### Prompt tuning (task 5, D-169)

Haiku 5.5, all 35 dev runs, full view, cut 120 s, one call per variant and run.

| Variant | Top-1 comp (95% CI) | Top-3 comp | Top-1 pair | Top-3 pair | False alarms /5 | Parse failures | Input mean | Output mean | EUR |
|---|---|---|---|---|---|---|---|---|---|
| V1 baseline | 29/30 (0.83-0.99) | 29/30 | 27/30 | 28/30 | 2 | 2 | 4,169 | 71 | 0.0174 |
| **V2 + span trees** | **30/30 (0.89-1.00)** | 30/30 | 28/30 | 30/30 | 0 | 0 | 4,982 | 88 | 0.0209 |
| V3 + table | 28/30 (0.79-0.98) | 28/30 | 25/30 | 26/30 | 1 | 2 | 5,478 | 75 | 0.0225 |

- Chosen: V2, by rule (1). Prompt sha256 `feab43fa...0983` (full value in the
  log). The app-only view will use V2 (D-169); no app-only dev calls were made.
- The split 30 / 29 / 28 comes from the strict parser, not localisation. All
  4 parse failures are answers with a valid top-1 and a lower candidate like
  gateway/none, which D-153 rejects. Three of them were fault runs with the
  correct top-1 component. Counted on top-1, all three variants would be 30/30.
- Top-1 pair: F1 is the weak fault in all variants (2 or 3 of 5).
- Dev accuracy is not a result: same 35 runs as the D-167 tuning, small
  selection bias, wide intervals.

### Spend

| | Calls | EUR |
|---|---|---|
| Smoke test (debug) | 3 | 0.0014 |
| Token measurement | 10 | 0.1026 |
| Tuning | 105 | 0.0608 |
| **Ledger total** | **118** | **0.1649** |

No open reservations. Tonight's cap was EUR 1.50; the project cap is EUR 3.

Stage 4 plan recomputed with V2 tokens (Opus output on V2 estimated at about
110 by scaling): spent 0.165, pre-freeze measurement 0.062, Haiku on 140 test
runs x 2 views, standard API, 0.167, Opus subset 60 runs by batch 0.731, Haiku
subset extras 0.090, reserve 0.30: **EUR 1.51**, inside EUR 3. Opus would
need to average about 17k input tokens per call before the plan broke the
cap. Nothing was shrunk.

### New decision

- **D-169 Prompt tuning procedure** (owner rules from the night plan; details
  proposed; written before results). Three variants, Haiku, 35 dev runs, full
  view; selection by top-1 component accuracy, then false alarms, then mean
  input tokens, then variant order.

### NEEDS JAKUB

1. **Parser vs schema (D-153).** The JSON schema allows a real component with
   fault type "none"; the parser then rejects the whole answer. This decided
   tonight's ranking. Options: keep; encode the pairing in the schema (anyOf),
   so structured output cannot produce it; or keep the valid candidates before
   the first invalid one. Any change comes after seeing dev results and needs
   a new entry.
2. **D-169 reading.** I read "plus span trees, plus per-service before/after
   table" as two separate additions to V1, not a cumulative V3. Say if you
   meant cumulative.
3. **sftp instead of rsync.** The server has no rsync; installing it would
   change the server, so I copied with sftp `get -R` (read-only, no command
   run there). Install rsync yourself if you want rsync next time.
4. **Ledger per worktree.** The guard enforces the cap per ledger file. Main's
   ledger is empty; this branch's has EUR 0.1649. On merge, keep both ledgers'
   lines (append-only) so the cap covers all spend.
5. **Haiku test calls, standard or batch.** Night plan 3 costed Haiku test
   calls on the standard API; PLAN.md D-060 has every test call on batch.
   Batch halves that line (EUR 0.167 to 0.084). The batch path is still not
   built (last report, item 8).
6. **`.gitleaksignore` added.** The pre-commit hook flagged 4 ledger lines
   whose purpose was "tokens:r_<hex>" (no secret; checked). I added their
   fingerprints to a new `.gitleaksignore` and use the prefix "measure:" now.
   I did not bypass the hook.
7. **T1 seeds (from T1's log, not mine):** D-165 dev/test seed ranges are
   waiting for your confirmation there.

## TEST_COMPLETE.md: Test set recording: stopped at the deadline, 92 of 140 runs


The batch did not record all 140 planned runs. It stopped at the owner's
deadline (2026-12-02T06:00Z) after 92 runs, as expected when it started at
18:09Z (about 93 fit at the dev pace). Nothing was scored and no LLM was called.

### Batch

- Code: tag `v0.1-freeze` (main aee6718), server checkout clean (D-170, D-171).
- Label test, order seed 20001 (D-030), schedule of 140 runs written to
  `recordings/test/.schedule/seed-20001.json` before run 1 (on the server).
- Same settings as the dev set: 30 rps (D-155), F3 8.55 rps (D-110).
- Planned: 20 per fault F1 to F6 and 20 controls.

### Result

| | F1 | F2 | F3 | F4 | F5 | F6 | Control | Total |
|---|---|---|---|---|---|---|---|---|
| Recorded | 15 | 14 | 14 | 10 | 10 | 15 | 14 | 92 |
| Planned | 20 | 20 | 20 | 20 | 20 | 20 | 20 | 140 |

- 92 of 92 runs ok and injection verified. All post-run checks healthy, no
  recovery window cut short. The 24 container restarts are the ones F2 and F5
  require (14 + 10).
- Reset failures: 0. Reruns: 0. Runs dropped: 0.
- Time range (incident times): 2026-12-01 18:11:54Z to 2026-12-02 05:50:21Z.
  Mean spacing 461 s per run (dev set: 456 s).
- The runner stopped before run 93 (F2) because it would have ended after the
  deadline. Runs 93 to 140 of the schedule were not started and their seeds are
  unused.
- One false start at 18:08Z: `uv` was not on the non-interactive PATH, nothing
  ran and no seed was used (log `recordings/test/batch-20001-uv-path.log`).
- Size on the server: 425 MB under `recordings/test/`.

### Open

- The class counts are unequal (10 to 15 per class) because the schedule is a
  seeded shuffle cut at run 92. The runner cannot resume a stopped schedule.
  Finishing the remaining 48 runs needs either a resume option (start at
  schedule index 93 with the same seed) or a decision to score the 92 as the
  test set.
- The server lock is free; the batch process has exited.


## MORNING_REPORT-v02.md: v0.2 capacity, headroom and debug runs, 2026-12-02

Branch v02. Server work approved by the owner (D-179), under the lock, stopping
on any failure. Nothing of the Coach backend was stopped, restarted or changed;
its units were read before and after every run. No LLM call was made; nothing
frozen; no dev or test run recorded.

### Result

Stopped at the dev gate (D-182, D-184): two of five conditions fail.

| Condition | Result |
|---|---|
| 1 headroom passed | yes, 20 rps (D-183) |
| 2 every fault visible in a raw signal | **no**: G09 (retriever empty index) |
| 3 G15 checker-call failure share at least 50% | **no**: 0.279 |
| 4 Coach units unchanged in every run | yes |
| 5 no qdisc left after any run | yes |

### Timeline (UTC)

- 14:0x to 14:2x: capacity survey (read only, 10 minutes): 4 CPUs, MemAvailable
  at least 6.27 of 7.76 GiB, CPU steal mean 0.04%. Coach units found:
  coach-backend.service (active), coach-backend-backup.timer (active, waiting),
  coach-backend-backup.service (inactive one-shot). Rule 6 fixed to compare
  units before and after a run (D-180).
- 14:3x: v0.1 stack stopped with `docker compose down`; server on v02; image
  built; v0.2 stack up and healthy; smoke request, worker, retriever and tc
  sidecar checked.
- 14:46 to 16:07: first headroom batch stopped before its first run: the proxy
  check sent HTTP to the v0.2 Redis proxies (harness bug, no load, no fault;
  D-181). Fixed and tested; owner approved resuming.
- 16:39 to 17:12: headroom at 30 rps: C3 (x1.5 spike) failed rule 3, load
  generator lag p99 101 ms. 17:12 to 17:44: headroom at 20 rps: all four runs
  pass all six rules. Load rate 20 rps (D-183).
- 17:45 to 19:25: 13 debug runs (one per scheduled condition): all ok and
  verified, qdisc clean, containers healthy; expected restarts only (G10 redis,
  C2 worker, G14 worker OOM-killed by the 95% ballast and started again).
- 19:3x: gate run; fails on conditions 2 and 3.

### Visibility (D-178)

Signal kinds that moved, per fault: G01 and G03 errors, latency, presence,
queue depth, client; G06 block rate, CPU, errors, latency, presence, client;
G07 anon memory, CPU, latency; G10 anon memory, CPU, latency, presence, queue
depth; G11 CPU, errors, latency, presence, queue depth; G12 and G15 block rate,
errors, latency, presence, client; G14 anon memory, block rate, presence; **G09
none**. Controls: plain none; restart decoy presence; load spike CPU, latency,
presence.

### Needs the owner

1. **G09 not visible.** Block share 0.045 -> 0.029, under the 3-standard-error
   limit (0.021) at about 200 checker calls per 10 s bin. Proposal (your rule):
   raise the malicious share of the load mix to about 20% for all runs, before
   dev (reasoning and cost in D-184). The fault is unchanged.
2. **G15 share 0.28.** Proposal (your rule, 8 to 10 ms): 10 ms. Every baseline
   checker call takes longer than 10 ms, so close to 100% are expected to fail:
   G15 passes the bar but becomes total. The gateway's timeout is per phase, not
   per call, which is why 20 ms gave 0.28 while 46% of calls take longer than
   20 ms in total. 12 ms would likely give 50% to 90% but is outside your range.
3. After either change: one G09 and one G15 debug run, the gate again, then the
   dev set and tuning as planned.

### Also done today

- Methods made v0.2-aware with v0.1 unchanged: golden test on synthetic
  recordings, and on the 92 real v0.1 test recordings 2,208 free diagnoses and
  736 LLM request hashes identical before and after (D-179).
- Gate, visibility, capacity and tuning scripts ready for v0.2 (`--topology
  v0.2`, D-182).
- README front page (main) and this archive file (main and v02).

### Server state now

Branch v02, v0.2 stack up and idle (10 containers), no runner process, lock
free, no netem anywhere. Recordings: `recordings/v02/headroom-30`,
`headroom-20`, `debug` (debug label; no dev or test data exists).


## MORNING_REPORT-v02-dev.md: v0.2 dev set and tuning, 2026-12-03

Branch v02. The gate passed after D-185 (D-186); the dev set was recorded and
both tuning procedures ran. **Stopped before the freeze**: D-187 condition 4
(not at floor) fails. No freeze, no tag, no test runs. Nothing of the Coach
backend was stopped, restarted or changed.

### Result

| D-187 condition | Result |
|---|---|
| 1 dev set 29 of 29 ok and verified, no qdisc left, Coach unchanged | yes |
| 2 tuning finished, no item changing a method, evidence or recording | yes |
| 3 not at ceiling (a method under 100% top-1 component) | yes: best 15 of 20 |
| 4 not at floor (no fault missed by every method on all its dev runs) | **no**: G09 and G15 |
| 5 LLM spend under EUR 3 | yes: EUR 1.94 |

### Top-1 component on the 20 dev fault runs (full view, cut 120 s, selected settings)

| Fault | Truth | Rules | Statistical | LLM V2 |
|---|---|---|---|---|
| G01 | mock_llm | 2 | 2 | 2 |
| G03 | mock_llm | 2 | 2 | 2 |
| G06 | retriever | 2 | 2 | 2 |
| G07 | retriever | 2 | 2 | 2 |
| G09 | retriever | **0** (checker) | **0** (none) | **0** (checker) |
| G10 | redis | 2 | 2 | 2 |
| G11 | redis | 0 (retriever) | 0 (retriever) | 1 |
| G12 | checker | 2 | 2 | 2 |
| G14 | worker | 0 (mock_llm) | 2 | 2 |
| G15 | gateway | **0** (mock_llm) | **0** (checker) | **0** (checker) |
| Total | | 12 | 14 | 15 |
| False alarms (9 controls) | | 0 | 0 | 0 |

Selected settings (D-188): rules `share_rise` 0.1, `block_shift` 0.05 (both
views); statistical full `z_threshold` 2.5, `bin_s` 5, `share_sd_floor` 0.05,
app-only `z_threshold` 2.5, `share_sd_floor` 0.05; LLM V2 (prompt sha256
`b9c94c80...`). App-only: rules 10, statistical 12 of 20.

G09 and G15 are the two conditions built to mislead: a silent retriever whose
symptom is a drop in the checker's block share, and a gateway setting whose
symptom is checker calls failing. All three methods blame the component where
the symptom shows. The LLM had the right component in its top 3 on 3 of the 4
runs. Each fault has only 2 dev runs.

### Timeline (UTC)

- 20:27 to 00:08: dev set, seed 30001, `--plan dev`, 20 rps: 29 runs, all ok
  and verified, qdisc clean, Coach units unchanged. Expected restarts only (C2
  worker restart decoy).
- 00:10: dev recordings copied to this Mac read-only (sftp, 128 MB).
- 00:12 to 01:16: D-167 tuning (2,916 rules and 135 statistical settings, 2
  workers). 00:20 to 00:30: D-169 tuning (87 Haiku calls, EUR 0.068, no API
  errors).

### Needs the owner

Condition 4 is your rule, so I stopped. Options:
1. **Freeze as tuned and record the test set.** G09 and G15 stay as the hard
   cases; a miss by every method is a result, and 2 dev runs per fault is
   thin evidence of a floor. Recommended: the other 8 faults separate the
   methods (12, 14 and 15 of 20), and condition 4 can be read on top 3, where
   only G09 on one run is missed by the LLM.
2. Drop G09 and G15 from the test schedule (8 faults, 64 fault runs, less
   power; D-179 counts change).
3. Change the faults or the evidence (new entry, debug runs, new dev set).

Whichever you choose, the freeze steps are ready: tests, freeze record, tag
`v0.2-freeze` with the prompt hash, `--plan test` at seed 35001.

### Server state now

Branch v02 at ef3aa7b, v0.2 stack up and idle (10 containers), no runner
process, lock free, no netem. Recordings: `recordings/v02/dev` (29 runs) plus
the headroom and debug roots. No test data exists.


## TEST_COMPLETE-v02.md: v0.2 test set recording: stopped by the owner after 84 of 110 runs


The owner stopped the batch at the end of block 6, after 84 of the 110 planned
runs, to get results sooner (D-192). No method ran on a test run before the stop
and D-192 were written.

### Batch

- Code: tag `v0.2-freeze`, server checkout clean (D-190).
- Label test, seed 35001, `--plan test`: 8 blocks of 13 conditions, plus one
  extra control in each of blocks 1 to 6 (110 runs). Schedule in
  `recordings/v02/test/.schedule/seed-35001.json` (on the server).
- 20 rps (D-183), Coach backup pause on.

### Result

| | Each fault (10) | control_plain | control_load_spike | control_restart | Total |
|---|---|---|---|---|---|
| Recorded | 6 | 8 | 8 | 8 | 84 |
| Planned | 8 | 10 | 10 | 10 | 110 |

- 84 of 84 runs ok and injection verified. Every post-run check is clean (no
  netem qdisc) and healthy, and no recovery window was cut short.
- The 20 container restarts are the ones the conditions cause: G10 redis (6),
  G14 worker (6), the restart decoy on the worker (8).
- Reset failures: 0. Reruns: 0. Runs dropped: 0.
- Coach backend: `coach-backend.service` and the backup timer were active in
  all 84 post-run snapshots. Nothing Coach was touched.
- Time range (incident times): 2026-12-03 09:54:43Z to 20:26:54Z.
- Size on the server: 371 MB under `recordings/v02/test/`.

### Stop

- A watcher stopped the runner (SIGTERM) at 20:31:32Z, 5 s after run 85 started
  its reset. Run 85's injector log shows only the reset start, so nothing was
  injected. Its folder is in `recordings/v02/test-aborted/`.
- Checked after the stop: lock free, no runner or load generator process,
  Toxiproxy with no toxics, no netem qdisc in the redis namespace, fault modes
  off in mock_llm and checker, no worker ballast, no stress-ng in the retriever,
  the live config hashes of checker, retriever and gateway equal to the normal
  files, all containers running and healthy (Jaeger restarted by run 85's reset
  step, which finished on its own).
- Runs 85 to 110 were not started; their seeds are unused.


## RESULTS-v02.md: v0.2 test results on the 84 runs (D-191, D-192)


Scored after D-192, with the D-191 plan and the D-190 frozen settings, by
`blastradius.scripts.evaluate_v02`. Full tables: `results/v02-test/results.md`
and `results.json`; Haiku subset run ids in `results/v02-test/subset.json`.
Per-run diagnoses stay local (not committed), as in v0.1.

### Primary comparisons (full view, cut 120 s, sample 1)

| Method | Top-1 component (60 fault runs) | Top-3 component | False alarm (24 controls) |
|---|---|---|---|
| Rules (baseline) | 0.63 [0.51, 0.74] | 0.63 | 0.00 [0.00, 0.14] |
| Statistical | 0.70 [0.57, 0.80] | 0.80 | 0.00 [0.00, 0.14] |
| LLM Haiku 5.5 | 0.72 [0.59, 0.81] | 0.87 | 0.12 [0.04, 0.31] |
| LLM Opus 5.5 | 0.92 [0.82, 0.96] | 1.00 | 0.33 [0.18, 0.53] |
| Random | 0.17 | 0.45 | 0.92 |

Exact McNemar against the rules, Holm over the 6 tests:

| Family | Method | b / c | p (Holm) | Reject | Diff [95% CI] |
|---|---|---|---|---|---|
| Top-1 | Statistical | 4 / 0 | 0.50 | no | +0.067 [+0.017, +0.133] |
| Top-1 | Haiku | 10 / 5 | 0.75 | no | +0.083 [-0.033, +0.217] |
| Top-1 | Opus | 18 / 1 | 0.0005 | yes | +0.283 [+0.167, +0.417] |
| False alarm | Statistical | 0 / 0 | 1.00 | no | 0 |
| False alarm | Haiku | 0 / 3 | 0.75 | no | +0.125 [0.000, +0.250] |
| False alarm | Opus | 0 / 8 | 0.039 | yes | +0.333 [+0.167, +0.542] |

- Opus localises the root component more often than the rules (significant),
  and raises more false alarms than the rules (significant). Statistical and
  Haiku are ahead of the rules on top-1, but not significantly with 60 runs.
- The tests have less power than planned (60 and 24 runs instead of 80 and 30,
  D-192).

### Descriptive

- Per fault (top-1, 6 runs each):
  - G09 (retriever empty index): missed by every method except Opus (2 of 6).
  - G15 (gateway misconfiguration): only Opus finds it (6 of 6); 0 for every
    other method.
  - G11 (redis network loss): missed by the rules and statistical (0 of 6);
    found by Haiku and Opus (6 of 6).
- False alarms per control type: Opus 6 of 8 on the restart decoy (it blames
  the restarted worker), 1 of 8 each on plain and load spike. Haiku 2 plain,
  1 load spike, 0 restart. Rules and statistical 0 everywhere.
- Haiku parse failures: 5 of 84 primary answers failed the strict parser and
  count as wrong (D-191): 4 fault runs and 1 control. In the one checked
  (r_e34a779ce074af51, G01), the first candidate was right but a later
  candidate paired a component with fault type `none`. Opus had none.
- App-only view (top-1 / false alarm): rules 0.50 / 0, statistical 0.60 / 0,
  Haiku 0.68 / 0.04. Opus did not run on this view (D-191).
- Evidence cuts (subset, 50 fault runs, 15 controls), Haiku full view top-1 at
  15/30/60/120 s: 36/37/38/36 of 50; false alarms 4/2/2/1 of 15. On all 84
  runs, rules 35/40/42/38 of 60 and statistical 38/38/39/42 of 60; statistical
  false alarms fall from 9 of 24 at 15 s to 0 at 120 s.
- Time to diagnosis (median, fault runs): rules and statistical 15.1 s, Haiku
  17.6 s (subset).
- Haiku run-to-run agreement (subset, samples 1 to 3): all three agree on 57 of
  65 runs.
- CPU steal: mean 0.01%, max 2% in any sample, so it does not explain the
  results.

### Cost

- Opus batch, 84 calls: EUR 1.27. Haiku, 493 calls: EUR 0.43. No API errors.
- Ledger after scoring: EUR 3.64 of the EUR 10 cap.

