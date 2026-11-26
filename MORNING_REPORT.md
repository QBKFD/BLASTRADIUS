# Morning report: stage 1, Mac side

Date: 2026-11-26. Scope: STAGE1.md steps 1 to 8. Docker was not built or run, the
server was not touched, nothing was pushed, and no paid API was called.

## What was built

| Area | Files | What it does |
|------|-------|--------------|
| common | `src/blastradius/common/` | Server-side Prometheus metrics (own registry per app, route template as label, `/healthz` and `/metrics` excluded), OpenTelemetry setup (OTLP over HTTP, batch processor 1 s), a runner that serves an app and its admin app on two ports in one process |
| checker | `src/blastradius/checker/`, `deploy/checker/*.yaml` | `/classify` with keyword score plus hash term, fixed SHA-256 CPU work, verdict counter, span attributes; admin `/admin/reload` and `/admin/config` (policy hash); normal and block-all policies |
| mock_llm | `src/blastradius/mock_llm/` | Messages API subset, Anthropic error shape, lognormal latency seeded by request id, deterministic answers; admin fault modes none, error, rate_limit (token bucket, Retry-After), latency |
| gateway | `src/blastradius/gateway/` | Redis INCR plus EXPIRE, checker call with fail closed, mock_llm call with 429 retries and seeded backoff, `llm.call` span with `llm.attempts`, `gateway.decision` |
| loadgen | `src/blastradius/loadgen/`, `data/prompts.jsonl` | Seeded Poisson schedule, open-loop runner with in-flight cap, CSV log, summary; prompt generator and the committed 2,000-prompt set |
| injector | `src/blastradius/injector/` | Interfaces (container control, admin API, policy store, Redis probe), F1 to F6 plus control as code, ground truth record, an inject/confirm/hold/revert/confirm executor; admin HTTP client and policy store implemented; docker control is an interface only (stage 2) |
| deploy | `deploy/Dockerfile`, `compose.yaml`, `prometheus.yml`, `jaeger.yaml`, `toxiproxy.json`, `.dockerignore` | Written, not built or run. Images pinned by tag and digest |
| scripts | `src/blastradius/scripts/` | Checker calibration, capacity test with the D-079 and D-083 rules, noise analysis (per-window percentiles, CV, vmstat steal, trace completeness) |
| tests | `tests/unit/`, `tests/integration/test_smoke.py` | Unit tests below; smoke test for the server, deselected by default |

## Test results

Last run, on the Mac at HEAD: `uv run ruff check .`, `uv run ruff format --check .`
and `uv run pytest` all pass. Ruff and the unit tests also passed before each commit.

```
104 passed, 1 deselected
```

The deselected test is the server smoke test (`pytest -m integration`). Unit tests
by file:

| File | Tests | Covers |
|------|-------|--------|
| test_checker.py | 13 | scoring determinism, threshold boundary, reload changes hash and verdicts, failed reload keeps old policy, admin routes absent from service app, span attributes |
| test_mock_llm.py | 16 (20 with parameters) | response shape, max_tokens, 400 error shape, latency determinism and lognormal fit, each fault mode, token bucket rate, Retry-After, reset, admin separation, span attribute |
| test_gateway.py | 13 (17 with parameters) | 200 path, block, Redis down 503, Redis timeout 503, rate limit 429, checker connect error, timeout, EOF, 500 and 503 all 403, LLM 503 not retried, LLM 429 retried then 200 or 502, backoff bounds, span attributes |
| test_loadgen.py | 7 | same seed same schedule, rate and client spread, open loop does not wait on responses, in-flight overflow, log round trip |
| test_prompts.py | 5 | committed file equals generator output, 5% mix, normal policy blocks exactly the malicious prompts, block-all blocks all |
| test_injector.py | 16 | each fault's inject, verify, revert, verify-reverted (F1, F3, F6 against the real admin apps), catalog equals the FAULTS.md table, ground truth keys and timestamps, unverified injection, failed revert |
| test_deploy_config.py | 9 | mem_limit and cpus match PLAN.md (total 2496m), every published port on 127.0.0.1, restart "no", images pinned, Toxiproxy ports match gateway settings, Prometheus jobs, Jaeger cap |
| test_scripts.py | 9 (12 with parameters) | calibration convergence, saturation rules, load rate = half rounded down, noise statistics, vmstat parsing |
| test_common.py, test_package.py | 6 (7 with parameters) | metric labels, exclusions, 500 on unhandled error, tracing exclusions |

Local process check (no Docker): mock_llm was started as a plain process on
localhost. Both ports answered, fault mode switched to 503, admin routes returned 404
on the service port, metrics were labelled as expected, and SIGTERM stopped both
servers (exit code 143).

## Commits (local only, not pushed)

```
9428e9d stage 1: calibration, capacity and noise analysis scripts, server smoke test
0f30b7b stage 1: Dockerfile, compose and Prometheus, Jaeger, Toxiproxy config (not run)
1e6d92f stage 1: injector interfaces, fault catalog, ground truth, tests
580e5d6 stage 1: load generator with seeded open-loop schedule and tests
92a1672 stage 1: synthetic prompt set with generator and tests
bf5084e stage 1: gateway service, retry policy, unit tests
9ba7722 stage 1: mock_llm service, fault modes, unit tests
837f68f stage 1: checker service, policies, unit tests
2ad641b stage 1: dependencies and common metrics, tracing, serving helpers
ab6f7b7 stage 1: accept D-069, mark provisional decisions
```

The commit that adds this report follows them.

## Network use

- PyPI, through `uv add`, into the project `.venv` only.
- Docker Hub, ghcr.io and the GitHub releases API: read-only lookups of image tags and
  digests.
- No paid API, no LLM call, no system-wide install.

## Decisions I made on my own

Logged in DECISIONS.md as proposed, before results:

- D-085: the checker's CPU work runs on the event loop, so requests are served one at
  a time and F4 shows as queueing.
- D-086: the FastAPI "receive" and "send" sub-spans are left out.
- D-087: `gateway.decision` gets a fourth value, `limited`, for the Redis limit 429.
- D-088: the gateway fails closed on any non-200 checker answer or a body that does
  not parse, not only on 500.
- D-089: Redis client retries are off, with a 50 ms total limit on the pipeline. The
  key TTL is 120 s.
- D-090: mock_llm details:
  - error decisions come from a hash of the request id;
  - the token bucket holds one second of capacity;
  - errors return at once;
  - invalid requests get a 400 in the Anthropic error shape;
  - tokens are counted roughly.
- D-091: load generator details:
  - request ids come from SHA-256 over (seed, index);
  - the log is CSV, gzip if the name ends in `.gz`;
  - the loadgen container idles and runs start with `exec`;
  - the latency seed is fixed at 0 for now.
- D-092: exactly 100 of the 2,000 prompts are malicious. Each has one policy phrase,
  and all weights are 1.0.
- D-093: fault mechanics:
  - F4 stress-ng timeout is the fault duration plus 30 s, stopped with `pkill`;
  - F2 pings Redis through `docker exec`, because Redis is not published;
  - F6 uses a runtime policy copy in a mounted directory.

  FAULTS.md is updated for F4 and F6.
- D-094: what the injector does when a step fails:
  - an injection that is never confirmed is still held, reverted and recorded as
    unverified;
  - a revert that is never confirmed raises an error, so the runner stops.
- D-095: capacity test latency is measured at the load generator. Unanswered requests
  count as errors. If no step saturates, no load rate is set.
- D-096: image versions and digests, a non-root user, Jaeger on OTLP over HTTP only,
  and no Toxiproxy health check. The apt packages are not version-pinned.
- D-097: `httpx.MockTransport` replaces respx (amends D-080). Integration tests are
  deselected by default.

## Things to check on the server

- `deploy/jaeger.yaml` follows the Jaeger v2 config format as I know it. It is the
  file most likely to need a fix at first start.
- The 50 ms Redis timeout (D-089) may be tight for a Python client under load. The
  baseline check will show any Redis-timeout 503s in normal operation.
- The checker serves one request at a time (D-085). At about 5 ms per request the
  ceiling is about 200 requests per second, far above the planned rate.
- `CHECKER_CPU_ITERATIONS` in compose is a placeholder (20,000) until calibration.
- The F3 rate (`rps`) is still a parameter. It is set from the normal mock_llm rate
  after the capacity test.
- The docker side of the injector (container control) and the stage 2 recorder are
  not written yet.

## Provisional decisions to confirm or change

One line each. Notes in brackets say where the build added detail.

- D-066: one package and one image for gateway, checker, mock_llm and loadgen.
- D-067: stress-ng in the shared image (procps added for `pkill`, D-093).
- D-068: admin endpoints on a second, uninstrumented server in the same process.
- D-070: OTel auto-instrumentation for FastAPI, httpx and redis; OTLP over HTTP;
  batch delay 1 s; no attribute names a fault (sub-spans left out, D-086).
- D-071: one uvicorn worker per service.
- D-072: synthetic prompt set of 2,000 prompts, 5% malicious; `prompt_id` and
  `prompt_label` removed from RCA views (exactly 100 malicious, D-092).
- D-073: keyword weights plus a hash term in [0, 0.3); threshold 0.9; block-all 0.0;
  CPU work calibrated to about 5 ms (runs on the event loop, D-085).
- D-075: open loop, 50 clients, in-flight cap 500, timeout 15 s, p99 lag under 50 ms.
- D-076: Redis rate limit of 1,000 per client per minute.
- D-077: published ports 18080, 16686, 9090, 8474, 19002, 19003, all on 127.0.0.1;
  Redis not published.
- D-080: unit tests run on the Mac without Docker (respx replaced, D-097).
- D-081: images pinned by tag and digest (done for all images, apt packages not
  pinned, D-096).
