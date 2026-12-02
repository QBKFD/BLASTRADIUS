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

<p align="center">
  <img src="docs/assets/key-results.svg" alt="Key results: every method localised 78 of 78 test faults; false alarms 0 of 14 for the statistical method vs 5 of 14 for rules; EUR 0.0006 per Claude Haiku diagnosis" width="100%">
</p>

## TL;DR

- **Every method found the faulty component in 78 of 78 test fault runs.** On a
  shallow system with loud faults, a simple z-score detector matches Claude.
- **The methods split on false alarms.** On 14 no-fault control runs the rule
  baseline raised 5 alarms, the statistical method 0. All 5 were traced to how
  `docker stats` reports memory.
- **LLMs are cheap but not better here.** Claude Haiku costs about EUR 0.0006 per
  diagnosis and gets the fault type right in 71 of 78 runs. Claude Opus types all
  48 of its subset correctly, at about EUR 0.024 per call.
- **Next: v0.2** puts distance between cause and symptoms (deeper call chains, a
  shared dependency, retries, graded and intermittent faults, decoy controls) to
  break the ceiling. Design: [V02_DESIGN.md](V02_DESIGN.md).

## How it works

<p align="center">
  <img src="docs/assets/pipeline.svg" alt="Pipeline: inject a seeded fault, record traces and metrics, hide the ground truth, diagnose with each method, score against the injector log" width="100%">
</p>

**Scope:** the benchmark measures fault localisation, not detection. Every method is
told when the incident started and must say which component caused it and with
which fault type.

- [PLAN.md](PLAN.md): stages, protocol, planned metrics, LLM budget
- [FAULTS.md](FAULTS.md): fault catalog, ground truth format, expected symptoms
- [DECISIONS.md](DECISIONS.md): every design decision, made before or after results
- [results/test/results.md](results/test/results.md): every result table

## Finding

On this system, which is shallow (one orchestrating gateway, three callees) and has
loud faults, every method except the random baseline names the right component in
every test fault run at the 120 s cut in the full view, so the primary metric is at
its ceiling and the preregistered test finds no difference. The methods differ
elsewhere:

- **False alarms on control runs.** Rules 5 of 14 (0.36), statistical 0 of 14,
  Haiku 5.5 1 of 14, Opus 5.5 0 of 12 (full view). All 5 rule false alarms are
  (mock_llm, memory_saturation), caused by how `docker stats` reports memory
  (see Limitations, D-174).
- **Fault typing.** Top-1 pair (component and fault type): rules and statistical
  78 of 78, Haiku 5.5 71 of 78 (0.91; all 7 misses are F1, 8 of 15 right),
  Opus 5.5 48 of 48 on its subset.
- **Less evidence.** In the app-only view (no container data, no `up`), top-1 pair
  drops to 0.82 (rules), 0.81 (statistical) and 0.73 (Haiku 5.5). Rules and
  statistical miss the type on all 10 F4 runs, where CPU saturation cannot be seen
  without container data (D-142), and on some F2 runs; Haiku misses most F1 and F4
  runs. At the 15 s cut, rules and statistical stay at 48 of 48 on the LLM subset
  and Haiku gets 47 of 48.

A harder version of the benchmark has to put distance between cause and symptoms;
that is the v0.2 design.

## The system under test

<p align="center">
  <img src="docs/assets/architecture.svg" alt="System under test: loadgen, gateway, redis, checker and mock_llm, with Toxiproxy on every edge and Jaeger, Prometheus and docker stats observing" width="100%">
</p>

Per request the gateway increments a Redis rate-limit counter, asks the checker
(a fake prompt classifier) for a verdict and, if allowed, calls mock_llm (a subset
of the Anthropic Messages API with fault modes). The checker fails closed: if it
cannot be reached the gateway answers 403. 429s from mock_llm are retried.

Stack: Python 3.12, FastAPI, OpenTelemetry, Jaeger 2.23, Prometheus 3.16,
Redis 8.12, Toxiproxy 2.13, Docker Compose on one shared VPS (4 shared vCores,
8 GB RAM). Load: open-loop Poisson at 30 requests per second (D-155). Every
published port is bound to 127.0.0.1.

## The six faults

| ID | Name | Component | Fault type | Injection |
|---|---|---|---|---|
| F1 | llm_outage_503 | mock_llm | error_responses | 503 on every request |
| F2 | redis_down | redis | unavailable | `docker compose stop redis` |
| F3 | llm_rate_limit_429 | mock_llm | rate_limited | token bucket at 30% of normal rate |
| F4 | checker_cpu_pressure | checker | cpu_saturation | `stress-ng` inside the checker container |
| F5 | checker_crash | checker | unavailable | `docker kill -s KILL checker` |
| F6 | checker_bad_config | checker | misconfiguration | block-all policy file and reload |

Each fault lasts 120 s. Control runs have no fault and a placebo incident time.
Methods choose from 5 components (including `none`) and 9 fault types, three of
which are never injected, so they cannot pick from the six injected pairs alone.
Expected symptoms and misleading signals per fault: [FAULTS.md](FAULTS.md).

## Methods

Every method gets the same input: one view of one recording cut at the incident
time plus the evidence window, the incident time, and a topology description. No
method sees the ground truth or the fault catalog. Output: a ranked list of
(component, fault type) candidates.

- **Rule baseline** (D-139): hand-written rules per component (unavailable, rate
  limited, error responses, misconfiguration, latency, resource), callees checked
  before the gateway. It lists only the rules that fired, so its top-3 is close to
  its top-1; it is not a ranking over all candidates.
- **Statistical** (D-141, D-143): z-scores of per-component features (error and
  timeout shares, latency, exclusive time, presence, CPU, memory, categorical
  output shifts) in 10 s bins against the pre-incident window, threshold 3,
  components without an anomalous callee ranked first.
- **LLM** (D-151, D-154, D-169): a plain-text evidence summary (per-component
  values before and during the incident, failed client calls, a 30 s timeline and
  request span trees), one structured-output call, strict JSON parsing. Claude
  Haiku 5.5 on every run, Claude Opus 5.5 on a 60-run subset; effort low,
  max_tokens 8000. A parse failure counts as wrong and is never re-run.
- **Random** (D-150): a seeded random ranking, for reference.

Two views of each recording (D-050, D-065): **full** (traces, all Prometheus
series including `up`, `docker stats`, host vmstat, loadgen log; primary) and
**app-only** (traces, service metrics and loadgen log only; secondary).

## Preregistered design

- **Dev/test split** (D-042, D-165, D-166). Methods were built and tuned on 35 dev
  runs (5 per fault and 5 controls) and debug runs only. Rule and statistical
  thresholds were searched on dev and kept at their defaults (D-168); three prompt
  variants were compared on dev and V2 chosen (D-169).
- **Freeze** (D-171). Method code is the commit tagged `v0.1-freeze`, with
  thresholds, prompt hash, model IDs and settings logged before the first test
  run. The runner refuses test seeds unless that tag is an ancestor of a clean
  HEAD.
- **Test set** (D-172). Seeded, interleaved order of faults and controls. 140 runs
  were planned; the recording stopped at the deadline after 92, and the 92 are
  the test set.
- **Primary comparison** (D-052, D-173). Top-1 component accuracy, full view,
  120 s cut, test fault runs pooled; statistical and Haiku 5.5 each against the
  rule baseline with an exact McNemar test, Holm correction, alpha 0.05, and a
  paired bootstrap CI of the difference. Everything else is descriptive.
- **Ground truth** comes from the injector only; runs are excluded only if the
  injector could not confirm the injection (none were).

## Results

<!-- results:begin -->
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

**App-only view (secondary)**

| Method | Top-1 component | Top-1 pair | Top-3 pair | False alarm (controls) |
|---|---|---|---|---|
| Rules | 0.95 [0.88, 0.98] 74/78 | 0.82 [0.72, 0.89] 64/78 | 0.82 [0.72, 0.89] 64/78 | 0.00 [0.00, 0.22] 0/14 |
| Statistical | 1.00 [0.95, 1.00] 78/78 | 0.81 [0.71, 0.88] 63/78 | 0.82 [0.72, 0.89] 64/78 | 0.00 [0.00, 0.22] 0/14 |
| LLM Haiku 5.5 | 1.00 [0.95, 1.00] 78/78 | 0.73 [0.62, 0.82] 57/78 | 0.91 [0.83, 0.96] 71/78 | 0.00 [0.00, 0.22] 0/14 |
| Random | 0.15 [0.09, 0.25] 12/78 | 0.04 [0.01, 0.11] 3/78 | 0.12 [0.06, 0.20] 9/78 | 0.79 [0.52, 0.92] 11/14 |
| Random guess (expected) | 0.200 | 0.030 | 0.091 | |

**Primary comparison** (preregistered): top-1 component, full view, 78 fault runs pooled, exact McNemar against the rule baseline, Holm over 2 methods, alpha 0.05.

| Method | b | c | p (Holm) | Difference [95% bootstrap CI] | Reject |
|---|---|---|---|---|---|
| Statistical | 0 | 0 | 1.0000 | +0.000 [+0.000, +0.000] | no |
| LLM Haiku 5.5 | 0 | 0 | 1.0000 | +0.000 [+0.000, +0.000] | no |

**LLM calls and cost** (standard API, list prices read on 2026-11-25, EUR with the budget guard's margin)

| Job (model/view/cut/sample) | Calls | Parse failures | Input tokens, mean | Output tokens, mean | EUR total |
|---|---|---|---|---|---|
| llm_haiku/app_only/120/s1 | 92 | 0 | 4,731 | 112 | 0.0535 |
| llm_haiku/full/15/s1 | 60 | 1 | 4,768 | 265 | 0.0402 |
| llm_haiku/full/30/s1 | 60 | 3 | 4,761 | 175 | 0.0372 |
| llm_haiku/full/60/s1 | 60 | 3 | 4,834 | 179 | 0.0378 |
| llm_haiku/full/120/s1 | 92 | 0 | 5,001 | 104 | 0.0559 |
| llm_haiku/full/120/s2 | 60 | 0 | 4,957 | 116 | 0.0365 |
| llm_haiku/full/120/s3 | 60 | 0 | 4,957 | 120 | 0.0367 |
| llm_opus/full/120/s1 | 60 | 0 | 4,957 | 78 | 1.4110 |
| **Test total** | **544** | | | | **1.7088** |

Haiku run-to-run agreement (subset, full view, 120 s, 3 samples): top-1 component equal in all 3 samples on 58 of 60 runs.
<!-- results:end -->

![Top-1 component and top-1 pair accuracy per method, full view](docs/figures/accuracy_full.png)

![False alarm rate on control runs per method and view](docs/figures/false_alarms.png)

![Top-1 component accuracy by evidence window on the LLM subset](docs/figures/evidence_window.png)

More tables (per fault, evidence window on all runs, time to diagnosis, host CPU
steal) are in [results/test/results.md](results/test/results.md).

## Limitations

- **Test set of 92 runs, not 140** (D-172). Classes are unequal (F4 and F5 10 runs
  each, F1 and F6 15), so pooled numbers weight F4 and F5 less, and every interval
  is wider than planned.
- **Ceiling on the primary metric.** Rules, statistical and Haiku 5.5 are all at
  78 of 78; McNemar has no discordant pairs, so the preregistered test cannot
  separate the methods. The 120 s cut, the full view and loud step faults make
  localisation easy here; the result says nothing about deeper systems.
- **Memory artefact behind the rule false alarms** (D-168, D-170, D-174).
  `docker stats` memory for mock_llm includes reclaimable kernel slab, about
  195 MiB in the dev control checked with cgroup `memory.stat`. The figure
  drifts towards the 0.9 limit threshold of the memory rule. The 5 test controls
  where it crossed 0.9 are the 5 rule false alarms. Kept as is by owner decision;
  for the test runs the slab cause is inferred, since they hold `docker stats`
  only.
- **LLMs at effort low** (D-061). Both models ran with effort low and no tuning of
  Opus on dev, so the results describe that setting, not the models' best.
- **Opus 5.5 only on a 60-run subset** (D-063, D-173): 48 fault runs and 12
  controls, full view, 120 s cut, one sample. It is not in the primary test.
- **Toxiproxy stale-DNS stall in F2 and F5** (D-162). When the Redis or checker
  container stops, one Toxiproxy dial to its old address can hang and block that
  proxy, so calls time out instead of failing fast; in one rerun the stall
  outlasted the fault. It is a race: some runs have it and some do not. Every
  method sees the same recordings.
- **Single shared VPS.** Load generator, stack and the owner's other service share
  4 shared vCores. CPU steal is reported per run (mean of per-run means 0.002%)
  but no run is excluded for it (D-173).
- **Small system, author bias.** Four components; top-3 component accuracy is near
  chance saturation (random guess 0.60). The person who wrote the faults also wrote
  the rule baseline.
- **Clean faults, given incident time.** Faults are step changes with exact start
  times, and the incident time is given, so detection is not measured.
- **Fault type F4 in the app-only view** cannot be typed as CPU saturation without
  container data (D-142). Rules and statistical name the checker with the wrong
  type on all 10 F4 runs there, Haiku 5.5 on 9.
- **Model versions.** LLM results depend on the model version and the date
  (prices read on 2026-11-25).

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

## Reproduction

```sh
scripts/setup-runtime.sh                       # before every `docker compose up`
docker compose -f deploy/compose.yaml up --build -d

# score stored recordings (free methods, LLM calls, report)
uv run python -m blastradius.scripts.evaluate free recordings/test --out out/test
uv run python -m blastradius.scripts.evaluate llm recordings/test --out out/test --cap 3.0 --env .env
uv run python -m blastradius.scripts.evaluate report recordings/test --out out/test

# charts and the README results block from results/test/results.json
uv run --group figures python -m blastradius.scripts.figures
uv run python -m blastradius.scripts.figures --check
```

`setup-runtime.sh` creates `runtime/checker/` owned by the current user and copies
the default checker policy into it. Jaeger 2.x serves only the v3 query API;
`src/blastradius/jaeger.py` wraps it.

## Licence

MIT, see [LICENSE](LICENSE).
