<p align="center">
  <img src="docs/assets/banner.svg" alt="BLASTRADIUS: can an LLM find the root cause of an outage?" width="100%">
</p>

<p align="center">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="Docker Compose" src="https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white">
  <img alt="OpenTelemetry" src="https://img.shields.io/badge/OpenTelemetry-traces-425CC7?logo=opentelemetry&logoColor=white">
  <img alt="Jaeger" src="https://img.shields.io/badge/Jaeger-2.23-66CFE3">
  <img alt="Prometheus" src="https://img.shields.io/badge/Prometheus-metrics-E6522C?logo=prometheus&logoColor=white">
  <img alt="Claude" src="https://img.shields.io/badge/LLM-Claude%20Haiku%20%7C%20Opus-D97757">
  <img alt="Tests" src="https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white">
  <img alt="Licence MIT" src="https://img.shields.io/badge/licence-MIT-green">
</p>

**BLASTRADIUS** is a benchmark for root cause analysis (RCA) on a small AI
microservice system. Known faults are injected into a running stack, the injector
logs the ground truth, and RCA methods (a rule baseline, a statistical method, two
Claude LLMs and a random baseline) are scored on the same recordings of traces and
metrics. The evaluation is preregistered: methods were tuned on a dev set and
frozen before a single test run was scored.

This page leads with **v0.2**, a 10-container system built so that symptoms
appear away from their cause. **v0.1**, a shallower system where every method hit
the ceiling, is summarised [below](#v01-the-ceiling).

<p align="center">
  <img src="docs/assets/key-results.svg" alt="Key results v0.2: Claude Opus found the root-cause component in 92% of 60 test faults vs 63% for the rule baseline (+28 points, p = 0.0005, Holm); Opus raised 8 false alarms on 24 controls vs 0 for rules, 6 of them on the worker restart decoy; EUR 0.015 per Opus diagnosis on the batch API" width="100%">
</p>

## TL;DR

- **Claude Opus finds the faulty component in 92% of test faults; the rule
  baseline in 63%.** On 60 held-out fault runs the difference is +28 points
  (95% CI +17 to +42), p = 0.0005 after Holm correction over 6 preregistered
  tests.
- **Opus raises more false alarms.** It names a culprit on 8 of 24 no-fault
  controls (rules and statistical: 0), 6 of them on a decoy where the worker
  restarts gracefully. This difference is also significant (p = 0.039, Holm).
- **The LLMs solve faults that the other methods cannot.** Only Opus finds the
  gateway misconfiguration (G15, 6 of 6; rules, statistical and Haiku 0 of
  6). Both LLMs
  find the Redis packet loss (G11, 6 of 6), which rules and statistical miss on
  every run.
- **Haiku and statistical are ahead of the rules, but not significantly** at
  n = 60 (+8 and +7 points, p = 0.75 and 0.50 after Holm).

## How it works

<p align="center">
  <img src="docs/assets/pipeline.svg" alt="Pipeline: inject a seeded fault, record traces and metrics, hide the ground truth, diagnose with each method, score against the injector log" width="100%">
</p>

**Scope:** the benchmark measures fault localisation, not detection. Every method is
told when the incident started and must say which component caused it and with
which fault type.

- [V02_DESIGN.md](V02_DESIGN.md): v0.2 topology, faults, controls, preregistration plan
- [PLAN.md](PLAN.md): stages, protocol, planned metrics, LLM budget
- [FAULTS.md](FAULTS.md): fault catalog, ground truth format, expected symptoms
- [DECISIONS.md](DECISIONS.md): every design decision, made before or after results
- [results/v02-test/results.md](results/v02-test/results.md): every v0.2 result table

## The system under test (v0.2)

<p align="center">
  <img src="docs/assets/architecture-v02.svg" alt="v0.2 system under test: loadgen calls the gateway, which calls redis, checker and mock_llm; the checker calls the retriever, which uses redis; a worker reads an audit stream from redis and calls mock_llm and the retriever. Each of the 9 edges runs through its own Toxiproxy proxy; Jaeger, Prometheus and docker stats observe" width="100%">
</p>

Per request the gateway increments a Redis rate-limit counter (fail open), asks
the checker (a prompt classifier) for a verdict and, if allowed, calls mock_llm (a
subset of the Anthropic Messages API with fault modes). The checker asks the
retriever for similar known attacks; the retriever caches embeddings in Redis and
computes them on a miss. The gateway also writes an audit event to a Redis stream,
which the worker consumes asynchronously: it asks mock_llm for a summary and has
the retriever index it.

Timeouts, retries and fallbacks move symptoms away from the cause (V02_DESIGN.md,
"Timeouts, retries and fallbacks"): with Redis down the gateway still answers,
because the rate limit fails open, and the sign is retriever CPU and stalled
audit work. A slow retriever shows as degraded checker verdicts, not as errors.

Redis, the retriever and mock_llm are each shared by two or three callers. Call
depth below the gateway is up to 3 (gateway to checker to retriever to Redis).
Load: open-loop Poisson at 20 requests per second with 20% malicious prompts
(D-183, D-185). Stack: Python 3.12, FastAPI, OpenTelemetry, Jaeger 2.23,
Prometheus, Redis, Toxiproxy, Docker Compose on one shared VPS. Every published
port is bound to 127.0.0.1.

### Faults and controls

Ten of the 15 defined fault conditions are scheduled (D-177, D-179). Each lasts
120 s.

| ID | Name | Component | Fault type | Injection |
|---|---|---|---|---|
| G01 | llm_partial_503_5pct | mock_llm | error_responses | 503 on 5% of requests |
| G03 | llm_partial_503_50pct | mock_llm | error_responses | 503 on 50% of requests |
| G06 | retriever_latency_500ms | retriever | added_latency | +500 ms Toxiproxy latency on both retriever proxies |
| G07 | retriever_cpu_pressure | retriever | cpu_saturation | `stress-ng` inside the retriever |
| G09 | retriever_empty_index | retriever | misconfiguration | index config pointed at an empty attack corpus, reload |
| G10 | redis_down | redis | unavailable | `docker compose stop redis` |
| G11 | redis_packet_loss | redis | network_loss | `tc netem loss 10%` in the Redis network namespace |
| G12 | checker_intermittent_500 | checker | error_responses | 500 on 50%, 10 s on and 20 s off |
| G14 | worker_memory_pressure | worker | memory_saturation | anonymous memory to 95% of the worker's limit |
| G15 | gateway_checker_timeout_12ms | gateway | misconfiguration | the gateway's checker timeout cut to 12 ms, reload |

Two faults are silent by design. **G09** produces no errors: the checker blocks
fewer malicious prompts, and the cause sits one hop below it. **G15** makes most
checker calls time out at the gateway, so the symptoms point at a healthy checker
while the cause is the entry point.

Three control types have no fault (D-179): **plain**; a **load spike** (load
x1.5 for 60 s); and a **restart decoy**, a graceful restart of the worker that
briefly removes a container. A method answering anything but `none` on a control
is a false alarm. Methods choose from 7 components (including `none`) and 9 fault
types and are not given the fault catalog.

## Methods

Every method gets the same input: one view of one recording cut at the incident
time plus the evidence window, the incident time, and a topology description. No
method sees the ground truth or the fault catalog. Output: a ranked list of
(component, fault type) candidates.

- **Rule baseline** (D-139, D-179): hand-written rules per component, callees
  checked before callers; in v0.2 it also reads checker block share and worker
  queue depth. Frozen with `share_rise` 0.1 and `block_shift` 0.05 (D-190). It
  lists only the rules that fired, so its top-3 is close to its top-1.
- **Statistical** (D-141, D-143): z-scores of per-component features against the
  pre-incident window; full view frozen at threshold 2.5 and 5 s bins (D-190).
- **LLM** (D-151, D-154, D-169): a plain-text evidence summary, one
  structured-output call, strict JSON parsing; prompt variant V2 chosen on dev.
  Claude Haiku 5.5 on every run in both views (standard API); Claude Opus 5.5 on
  every run, full view (Message Batches API). Effort low, max_tokens 8000. A
  parse failure counts as wrong and is never re-run.
- **Random** (D-150): a seeded random ranking, for reference.

Two views of each recording (D-050, D-065): **full** (traces, all Prometheus
series, `docker stats`, host vmstat, loadgen log; primary) and **app-only**
(traces, service metrics and loadgen log; secondary).

## Preregistered design (v0.2)

- **Dev set and tuning** (D-182, D-188). 29 dev runs (2 per fault, 3 per control
  type). Rule and statistical parameters were searched on dev and the LLM prompt
  variant chosen on dev.
- **Floor override** (D-189). The freeze condition "no fault missed by every
  method on dev" failed on G09 and G15. Both had passed the visibility check, and
  the LLM had the true component in its top 3 on 3 of their 4 dev runs, so the
  owner kept them unchanged.
- **Freeze** (D-190). Method code is the commit tagged `v0.2-freeze`, with
  parameters, prompt hash, model IDs and settings recorded before the first test
  run. The runner refuses test seeds unless that tag is an ancestor of a clean
  HEAD.
- **Scoring plan** (D-191), written before any method ran on a test run.
  Primary comparisons, full view, 120 s cut: statistical, Haiku 5.5 and Opus 5.5
  each against the rule baseline on (1) top-1 component over the fault runs and
  (2) false alarms on the controls. Exact McNemar, Holm over all 6 tests,
  alpha 0.05, paired bootstrap CIs. Everything else is descriptive.
- **Test set** (D-192). Seeded blocks of all 13 conditions; 110 runs were planned.
  The owner stopped the recording at the end of block 6, before any scoring, so
  the test set is 84 runs: 6 per fault and 8 per control type, all with injection
  verified.

## Results (v0.2)

<!-- v02-results:begin -->
<!-- Generated by `python -m blastradius.scripts.figures_v02` from results/v02-test/results.json. Do not edit by hand. -->

Test set: 84 runs, 60 fault runs (10 faults, 6 each) and 24 controls (plain 8, load spike decoy 8, restart decoy 8); excluded (injection not verified): 0. Full view, evidence cut 120 s, sample 1. Proportions are value [Wilson 95% CI] k/n.

| Method | Top-1 component | Top-3 component | False alarm (controls) |
|---|---|---|---|
| Rules | 0.63 [0.51, 0.74] 38/60 | 0.63 [0.51, 0.74] 38/60 | 0.00 [0.00, 0.14] 0/24 |
| Statistical | 0.70 [0.57, 0.80] 42/60 | 0.80 [0.68, 0.88] 48/60 | 0.00 [0.00, 0.14] 0/24 |
| LLM Haiku 5.5 | 0.72 [0.59, 0.81] 43/60 | 0.87 [0.76, 0.93] 52/60 | 0.12 [0.04, 0.31] 3/24 |
| LLM Opus 5.5 | 0.92 [0.82, 0.96] 55/60 | 1.00 [0.94, 1.00] 60/60 | 0.33 [0.18, 0.53] 8/24 |
| Random | 0.17 [0.09, 0.28] 10/60 | 0.45 [0.33, 0.58] 27/60 | 0.92 [0.74, 0.98] 22/24 |
| Random guess (expected) | 0.143 | 0.429 | |

**Primary comparisons** (preregistered, D-191): full view, each method against the rule baseline, exact McNemar, Holm over 6 tests, alpha 0.05. b: method right and baseline wrong (for false alarms: baseline alarms, method does not); c: the reverse. The difference is method minus rules: accuracy for top-1, false alarm rate for controls.

| Family | Method | n | b | c | p | p (Holm) | Difference [95% bootstrap CI] | Reject |
|---|---|---|---|---|---|---|---|---|
| Top-1 component | Statistical | 60 | 4 | 0 | 0.1250 | 0.5000 | +0.067 [+0.017, +0.133] | no |
| Top-1 component | LLM Haiku 5.5 | 60 | 10 | 5 | 0.3018 | 0.7500 | +0.083 [-0.033, +0.217] | no |
| Top-1 component | LLM Opus 5.5 | 60 | 18 | 1 | 0.0001 | 0.0005 | +0.283 [+0.167, +0.417] | yes |
| False alarm | Statistical | 24 | 0 | 0 | 1.0000 | 1.0000 | +0.000 [+0.000, +0.000] | no |
| False alarm | LLM Haiku 5.5 | 24 | 0 | 3 | 0.2500 | 0.7500 | +0.125 [+0.000, +0.250] | no |
| False alarm | LLM Opus 5.5 | 24 | 0 | 8 | 0.0078 | 0.0391 | +0.333 [+0.167, +0.542] | yes |

**LLM calls and cost** (EUR with the budget guard's margin). Haiku 5.5 (standard API): 493 calls, EUR 0.43, 26 parse failures; on the primary job 5 of 84 failed to parse, EUR 0.0009 per diagnosis. Opus 5.5 (batch API): 84 calls, EUR 1.27, 0 parse failures; on the primary job 0 of 84 failed to parse, EUR 0.0151 per diagnosis.

Haiku run-to-run agreement (subset, 3 samples): top-1 component equal in all 3 on 57 of 65 runs.
<!-- v02-results:end -->

![v0.2 top-1 and top-3 component accuracy per method, full view](docs/figures/v02/accuracy.png)

![v0.2 false alarm rate per control type and method](docs/figures/v02/false_alarms.png)

![v0.2 top-1 component per fault and method](docs/figures/v02/per_fault.png)

### Key findings

- **Opus vs rules: +28 points** on top-1 component (0.92 vs 0.63, 55 vs 38 of 60
  fault runs; b = 18, c = 1; p = 0.0005 after Holm). It is the only one of the
  three preregistered accuracy comparisons that rejects.
- **Opus false alarms: 8 of 24 controls**, against 0 for rules and statistical
  (p = 0.039 after Holm). Six of the 8 are on the restart decoy (6 of 8 restart
  runs), where Opus blames the worker that restarted; 1 each on plain and load
  spike controls. Haiku raises 3 (2 plain, 1 load spike).
- **Opus is the only method that localises G15**, the gateway's own timeout
  misconfiguration: 6 of 6; rules, statistical and Haiku 0 of 6. They follow the
  symptoms: rules name mock_llm, statistical and Haiku the checker, on all 6 runs.
- **The LLMs catch G11** (Redis 10% packet loss): Haiku and Opus 6 of 6, rules
  and statistical 0 of 6.
- **G09 stays the hardest fault**: Opus 2 of 6; rules, statistical and Haiku
  0 of 6.
- **Haiku and statistical are not significant at n = 60**: Haiku +8 points
  (b = 10, c = 5, p = 0.75 after Holm), statistical +7 points (b = 4, c = 0,
  p = 0.50).

More tables (per fault, app-only view, evidence windows of 15 to 60 s, time to
diagnosis, run-to-run agreement, host CPU steal) are in
[results/v02-test/results.md](results/v02-test/results.md).

## Limitations (v0.2)

- **84 test runs, not 110** (D-192). The recording was stopped by the owner at a
  block boundary, so the counts stay balanced, but every interval is wider than
  planned and the tests have less power (60 fault runs and 24 controls instead of
  80 and 30).
- **6 runs per fault.** Per-fault rates are coarse: 6 of 6 has a Wilson 95% CI of
  0.61 to 1.00.
- **Haiku parse failures counted as wrong.** 5 of Haiku's 84 primary answers
  (4 fault runs, 1 control) failed the strict parser and count as wrong under the
  preregistered rule (D-191, D-153). In the one inspected, the first candidate
  was right but a later one paired a component with fault type `none`. Opus had
  no parse failures.
- **Floor override for G09 and G15** (D-189). Both faults were missed by every
  tuned method on dev and were kept by owner decision. They are where the methods
  differ most.
- **Single shared VPS.** The stack, load generator and the owner's other service
  share one host. CPU steal is reported per run (mean of per-run means 0.01%,
  highest sample 2%); no run is excluded for it.
- **Component balance.** Three of the 10 faults are in the retriever (D-179).
  The methods are not given the catalog, but the skew is part of the pooled
  numbers.
- **LLMs at effort low, Opus on the full view only** (D-061, D-191). The results
  describe that setting, not the models' best.
- **Small system, author bias, given incident time.** Six services; the person
  who wrote the faults also wrote the rule baseline; faults have exact start
  times and detection is not measured. LLM results depend on the model version
  and date.

## v0.1: the ceiling

v0.1 was a shallow system (one gateway and three callees: Redis, checker,
mock_llm) with six loud faults. On its 92-run test set (D-172) every method except
random named the right component in all 78 fault runs at the 120 s cut, so the
preregistered primary test had no discordant pairs and found no difference. The
methods split only on false alarms (rules 5 of 14 controls, all traced to how
`docker stats` reports memory, D-174) and on fault typing. That ceiling is why
v0.2 puts distance between cause and symptoms. Code: tag `v0.1-freeze`; design:
[PLAN.md](PLAN.md), architecture:
[docs/assets/architecture.svg](docs/assets/architecture.svg).

<!-- v01-results:begin -->
<!-- Generated by `python -m blastradius.scripts.figures` from results/test/results.json. Do not edit by hand. -->

Test set: 92 runs (F1 15, F2 14, F3 14, F4 10, F5 10, F6 15, controls 14). Proportions are shown as value [Wilson 95% CI] k/n. Evidence cut 120 s, sample 1. Opus 5.5 ran only on the LLM subset (48 fault runs, 12 controls).

**Full view (primary)**

| Method | Top-1 component | Top-1 pair | Top-3 pair | False alarm (controls) |
|---|---|---|---|---|
| Rules | 1.00 [0.95, 1.00] 78/78 | 1.00 [0.95, 1.00] 78/78 | 1.00 [0.95, 1.00] 78/78 | 0.36 [0.16, 0.61] 5/14 |
| Statistical | 1.00 [0.95, 1.00] 78/78 | 1.00 [0.95, 1.00] 78/78 | 1.00 [0.95, 1.00] 78/78 | 0.00 [0.00, 0.22] 0/14 |
| LLM Haiku 5.5 | 1.00 [0.95, 1.00] 78/78 | 0.91 [0.83, 0.96] 71/78 | 0.96 [0.89, 0.99] 75/78 | 0.07 [0.01, 0.31] 1/14 |
| LLM Opus 5.5 (subset) | 1.00 [0.93, 1.00] 48/48 | 1.00 [0.93, 1.00] 48/48 | 1.00 [0.93, 1.00] 48/48 | 0.00 [0.00, 0.24] 0/12 |
| Random | 0.15 [0.09, 0.25] 12/78 | 0.04 [0.01, 0.11] 3/78 | 0.12 [0.06, 0.20] 9/78 | 0.79 [0.52, 0.92] 11/14 |
| Random guess (expected) | 0.200 | 0.030 | 0.091 | |

**Primary comparison** (preregistered): top-1 component, full view, 78 fault runs pooled, exact McNemar against the rule baseline, Holm over 2 methods, alpha 0.05.

| Method | b | c | p (Holm) | Difference [95% bootstrap CI] | Reject |
|---|---|---|---|---|---|
| Statistical | 0 | 0 | 1.0000 | +0.000 [+0.000, +0.000] | no |
| LLM Haiku 5.5 | 0 | 0 | 1.0000 | +0.000 [+0.000, +0.000] | no |
<!-- v01-results:end -->

![v0.1 top-1 component and top-1 pair accuracy per method, full view](docs/figures/accuracy_full.png)

Every v0.1 table (app-only view, per fault, evidence windows, cost, agreement) is
in [results/test/results.md](results/test/results.md).

## Development

Requires [uv](https://docs.astral.sh/uv/) and
[gitleaks](https://github.com/gitleaks/gitleaks).

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest
git config core.hooksPath .githooks   # once per clone: gitleaks pre-commit hook
```

Secrets go in `.env` (git-ignored); see `.env.example`. LLM calls go through a
budget guard with an append-only ledger (`llm_spend/ledger.jsonl`) and a hard cap.

## Reproduction (v0.2)

```sh
scripts/setup-runtime-v02.sh                   # before every `docker compose up`
docker compose -p blastradius -f deploy/v02/compose.yaml up --build -d

# record (the test label needs the v0.2-freeze tag as an ancestor of a clean HEAD)
uv run python -m blastradius.v02.run --label test --plan test --seed 35001 \
    --rate 20 --g04-rps 11.4 --root recordings/v02/test

# score stored recordings: subset draw, free methods, Haiku, Opus batch, report
uv run python -m blastradius.scripts.evaluate_v02 subset recordings/v02/test --out results/v02-test
uv run python -m blastradius.scripts.evaluate_v02 free   recordings/v02/test --out results/v02-test
uv run python -m blastradius.scripts.evaluate_v02 llm    recordings/v02/test --out results/v02-test --cap 10
uv run python -m blastradius.scripts.evaluate_v02 opus   recordings/v02/test --out results/v02-test --cap 10
uv run python -m blastradius.scripts.evaluate_v02 report recordings/v02/test --out results/v02-test

# charts and README results blocks from results.json (v0.2 and v0.1)
uv run --group figures python -m blastradius.scripts.figures_v02
uv run python -m blastradius.scripts.figures_v02 --check
uv run python -m blastradius.scripts.figures --check
```

v0.1 is reproduced with `scripts/setup-runtime.sh`, `deploy/compose.yaml` and
`blastradius.scripts.evaluate` (tag `v0.1-freeze`). Jaeger 2.x serves only the
v3 query API; `src/blastradius/jaeger.py` wraps it.

## Licence

MIT, see [LICENSE](LICENSE).
