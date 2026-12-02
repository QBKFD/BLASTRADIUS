# Faults

Report files named in this document (STAGE1.md, DAY_REPORT.md, MORNING_REPORT*.md,
TEST_COMPLETE.md) are sections of [docs/archive/REPORTS.md](docs/archive/REPORTS.md)
since 2026-12-02.

Initial fault catalog for the toy system (stage 1 topology, see PLAN.md). Expected
symptoms are hypotheses written before any run. They are checked on dev runs in
stage 2; any difference is written here and marked "revised after dev runs".

RCA methods are not given this file.

Topology (D-044): the gateway orchestrates. Per request it increments a Redis
counter, asks the checker for a verdict, and if allowed calls mock_llm itself. The
checker makes no outgoing calls. Symptoms below follow from that.

## Summary

| ID | Name                 | Difficulty        | Component | Fault type       | Injection                        |
|----|----------------------|-------------------|-----------|------------------|----------------------------------|
| F1 | llm_outage_503       | easy              | mock_llm  | error_responses  | mock_llm admin: 503 on 100%      |
| F2 | redis_down           | easy              | redis     | unavailable      | `docker compose stop redis`      |
| F3 | llm_rate_limit_429   | propagating       | mock_llm  | rate_limited     | mock_llm admin: token bucket     |
| F4 | checker_cpu_pressure | propagating       | checker   | cpu_saturation   | `stress-ng` in checker container |
| F5 | checker_crash        | silent/misleading | checker   | unavailable      | `docker kill -s KILL checker`    |
| F6 | checker_bad_config   | silent/misleading | checker   | misconfiguration | block-all policy file + reload   |

Fault duration: 120 s for every fault (see PLAN.md, experiment protocol).

## Label vocabulary

Components: `gateway`, `checker`, `mock_llm`, `redis`, `none`.

Fault types: `unavailable`, `error_responses`, `rate_limited`, `cpu_saturation`,
`memory_saturation`, `added_latency`, `network_loss`, `misconfiguration`, `none`.

The vocabulary includes types that are never injected in the initial catalog
(`memory_saturation`, `added_latency`, `network_loss`), so a method cannot pick from
exactly the six injected pairs.

## Normal operation (reference)

- Load: open-loop Poisson at a fixed rate (set in stage 1). About 95% benign prompts,
  5% malicious.
- gateway: 200 for allowed prompts, 403 for blocked (about 5%), no 5xx. Its latency
  is Redis + checker + (for allowed prompts) mock_llm.
- checker: receives every request that passes the Redis step; verdict "allow" about
  95%, "block" about 5%; latency about the fixed CPU work (about 5 ms).
- mock_llm: receives about 95% of the gateway rate (allowed prompts only), latency
  from a lognormal (median about 300 ms, set in stage 1).
- redis: one INCR plus EXPIRE per gateway request.
- Errors: 5xx counts are errors; 403 blocks are not errors.

## Ground truth record

Written by the injector into `recordings/<run_id>/ground_truth.json`:

```json
{
  "run_id": "r_<random>",
  "fault_id": "F1",
  "fault_name": "llm_outage_503",
  "difficulty": "easy",
  "component": "mock_llm",
  "fault_type": "error_responses",
  "params": {"status": 503, "rate": 1.0},
  "inject_issued_at": "2026-01-01T00:00:00.000000Z",
  "inject_confirmed_at": "2026-01-01T00:00:00.120000Z",
  "revert_issued_at": "2026-01-01T00:02:00.130000Z",
  "revert_confirmed_at": "2026-01-01T00:02:01.900000Z",
  "injection_verified": true,
  "injector_git_sha": "<sha>"
}
```

- Scored fault window: `[inject_issued_at, revert_issued_at]` (D-160; it started at
  `inject_confirmed_at` before), the same start as the incident time. The 120 s
  hold still counts from `inject_confirmed_at`; both times are in the record.
- Incident time given to RCA methods: `inject_issued_at`, the moment the injector
  issues the command (D-120; was `inject_confirmed_at`). The confirmation time stays
  in the record.
- Control runs: `fault_id`, `component` and `fault_type` are `none`; timestamps are the
  placebo incident time.
- `injection_verified` is based only on the injector's own check (listed per fault
  below), never on observed symptoms. A run with `false` is excluded and repeated;
  excluded runs are counted and reported.

## F1 llm_outage_503 (easy)

- **Injection:** `POST /admin/fault` on mock_llm admin port,
  `{"mode": "error", "status": 503, "rate": 1.0}`.
- **Verify:** `GET /admin/fault` returns the same mode.
- **Revert:** `POST /admin/reset`, then `GET /admin/fault` returns `none`.
- **Ground truth:** `mock_llm`, `error_responses`.
- **Expected symptoms:**
  - mock_llm: 503 on all requests; server latency drops (fails fast); request rate
    unchanged (503 is not retried).
  - gateway: mock_llm client spans end with 503; 502 to the client for about 95% of
    requests (all allowed prompts); blocked prompts still get 403; latency drops.
  - checker: unchanged (traffic, verdicts, latency).
  - redis: unchanged.
  - client: about 95% 5xx.
- **Misleading signals:** errors appear at gateway and mock_llm. A "component with
  most errors" or "entry point with errors" rule could pick gateway.

## F2 redis_down (easy)

- **Injection:** `docker compose stop redis`.
- **Verify:** container state `exited`; a Redis PING from the injector fails.
- **Revert:** `docker compose start redis`; PING succeeds; gateway health OK.
- **Ground truth:** `redis`, `unavailable`.
- **Expected symptoms:**
  - redis: no data (no exporter); full view only: its container disappears from
    running containers in `docker stats`.
  - gateway: 503 on every request; every Redis client span ends with status ERROR:
    either a connection error (reset or EOF from Toxiproxy, a few ms) or, during the
    Toxiproxy stall below, a timeout at the gateway's 200 ms Redis limit (D-117),
    marked `error.type = "timeout"` (D-158). Latency is a few ms during the fast
    part and about 200 ms during the stall.
  - checker: request rate falls to about 0 (the Redis step comes first).
  - mock_llm: request rate falls to about 0.
  - client: about 100% 503.
- **Misleading signals:** the only component returning errors is gateway. checker and
  mock_llm traffic drops could be read as a problem there. The correct answer needs
  the Redis client spans or the missing Redis container.
- **Known harness behaviour: Toxiproxy stale-DNS stall.** Stopping the container
  removes its name from Docker's DNS, but not at once. If a new connection reaches
  Toxiproxy in that moment, Toxiproxy dials the stopped container's old address;
  nothing answers there, and the dial hangs until "no route to host" (71 s for
  Redis and 72 s for the checker in the 30 rps debug runs). While that one dial
  hangs, Toxiproxy accepts no other connection on that proxy, so every new call
  from the gateway waits unanswered until the gateway's own limit ends it (200 ms
  for Redis, 1 s for the checker). After the dial fails, the name no longer
  resolves, and each new dial fails at once ("no such host"), so calls fail in a
  few ms. Whether the stall happens, and how long it lasts, is a race: it did not
  happen in the F2 debug run at 04:15, and it covered about 60% of the fault window
  in later runs. The fault is still injected by stopping the container (owner,
  2026-11-29), because that keeps the full-view evidence (container state, `up`);
  the stall is part of what the recordings show, and every method sees the same
  recordings. With D-158 the timed-out calls carry status ERROR and `error.type =
  "timeout"`.
  The stall can outlast the fault: in the F5 rerun r_50937f4fb8a5ea49 the stuck
  dial lasted 134.5 s ("connection timed out"), 13.7 s past the revert, and the
  queued connections kept new calls timing out until about 64 s after the revert,
  so that run's recovery is contaminated. The methods' views end at incident time
  + 120 s, so their evidence is not affected; a stall that outlasted a run would
  reach the next run's settle phase (see DAY_REPORT.md for a proposed check).
- **View note:** in the app-only view there is no Redis exporter and no container
  data, and no metric reports the gateway's Redis errors (D-069). A method that uses
  only metrics cannot name Redis for F2 in that view; it sees gateway 503s and traffic
  drops at checker and mock_llm. Traces (Redis client spans) or the full view are
  needed.

## F3 llm_rate_limit_429 (propagating)

- **Injection:** `POST /admin/fault` on mock_llm,
  `{"mode": "rate_limit", "rps": R, "retry_after_s": 1}`, where R is 30% of the
  normal mock_llm request rate (absolute value fixed after the stage 1 capacity test).
- **Verify:** `GET /admin/fault` returns the same mode and R.
- **Revert:** `POST /admin/reset`, read back `none`.
- **Ground truth:** `mock_llm`, `rate_limited`.
- **Expected symptoms:**
  - mock_llm: mix of 200 and 429; request rate goes up because of gateway retries
    (up to 3 attempts per prompt); latency of successful calls about normal.
  - gateway: latency up by backoff and Retry-After waits (up to about 2 s extra);
    part of the requests return 502 after the last retry; several mock_llm client
    spans per request, most ending in 429.
  - checker: unchanged.
  - redis: unchanged.
  - client: higher tail latency, partial 5xx.
- **Misleading signals:** the extra latency is backoff waiting inside gateway spans,
  between the mock_llm client spans, so exclusive-time analysis may blame the
  gateway. The 429 client spans point to mock_llm.

## F4 checker_cpu_pressure (propagating)

- **Injection:** `docker exec -d checker stress-ng --cpu 2 --timeout 150s --temp-path /tmp` (fault
  duration plus 30 s, so it cannot end before the revert; the revert stops it). The checker
  container has `cpus: 1.0`, so stress-ng competes with the checker inside the same
  CPU quota and does not load the rest of the host beyond one core.
- **Verify:** `docker top checker` lists stress-ng processes.
- **Revert:** stop stress-ng inside the container (`pkill stress-ng`), confirm none
  are left.
- **Ground truth:** `checker`, `cpu_saturation`.
- **Expected symptoms:**
  - checker: server span latency median about 1.3 times baseline and p95 about 6
    times (revised after dev runs: debug run r_a7d0fb858bb3f6ce at 30 rps, p50 6.3
    -> 8.0 ms, p95 11.7 -> 70.5 ms; the first expectation was about 3 times for every
    request). Most requests are barely slower; the tail grows as CPU throttling and
    queueing hit some of them. No errors; full view only: `docker stats` CPU near
    the 1.0 limit (100 to 103%).
  - gateway: latency up (waits on the checker). If checker latency exceeds the 1 s
    gateway timeout, the gateway fails closed and returns 403 for those requests.
    At the planned load this should affect at most the tail; dev runs will show.
  - mock_llm: request rate about unchanged (slightly lower if some requests are
    blocked by fail closed), latency normal.
  - redis: unchanged.
  - client: higher latency, few or no errors, possibly a small rise in 403.
- **Misleading signals:** gateway latency rises too. Any fail-closed blocks look like
  F5 or F6 on a small scale. One extra busy core may raise host CPU steal and slow
  other containers a little.

## F5 checker_crash (silent/misleading)

- **Injection:** `docker kill -s KILL checker`. Restart policy is `no` during
  experiments, so the container stays down until revert.
- **Verify:** container state `exited`, exit code 137.
- **Revert:** `docker start checker`, wait for its health check.
- **Ground truth:** `checker`, `unavailable`.
- **Expected symptoms:**
  - checker: no spans, its metric series stop; full view only: Prometheus
    `up{job="checker"}` is 0 and the container disappears from running containers in
    `docker stats`.
  - gateway: every checker client span ends with status ERROR (a connection error,
    or during the Toxiproxy stall an httpx ReadTimeout at the gateway's 1 s checker
    timeout); fail closed, so every request gets 403 "blocked"; no 5xx. Latency
    drops (no LLM call) when the calls fail fast, and rises to about 1 s during
    the stall (debug run r_2d97b01e8af9e408: client p50 1015 ms).
  - mock_llm: request rate falls to about 0.
  - redis: unchanged.
  - client: about 100% 403, no errors.
- **Misleading signals:** from the client side it looks the same as F6 or as a wave of
  malicious prompts. Error-rate rules see nothing. mock_llm traffic drop could be read
  as a mock_llm problem. Distinguishing signals: gateway client span errors, no
  checker spans, checker series stop (and `up` = 0 in the full view).
- **Known harness behaviour: Toxiproxy stale-DNS stall.** As under F2: the checker
  container's name lingers briefly in Docker's DNS, one Toxiproxy dial to its old
  address hangs (72 s in debug run r_2d97b01e8af9e408), and the checker proxy
  accepts nothing meanwhile, so the gateway's checker calls end at its 1 s timeout
  (recorded as ERROR by the httpx instrumentation). It is a race; the 08:58 F5
  debug run at 40 rps failed fast throughout. The fault is still injected by
  killing the container (owner, 2026-11-29), and every method sees the same
  recordings. The stall can outlast the fault (134.5 s in rerun
  r_50937f4fb8a5ea49; see F2).

## F6 checker_bad_config (silent/misleading)

- **Injection:** atomically replace the checker policy file with
  `policy_block_all.yaml` (the runtime copy in `runtime/checker/`; the container
  mounts that directory, not the file, so the rename is visible inside it) (threshold set to 0.0 instead of the normal value, so every
  prompt scores at or above it), then `POST /admin/reload` on the checker admin port.
- **Verify:** `GET /admin/config` returns the hash of the block-all policy.
- **Revert:** restore the normal policy file, reload, read back its hash.
- **Ground truth:** `checker`, `misconfiguration`.
- **Expected symptoms:**
  - checker: up and serving; verdict "block" on 100% of prompts; no errors; latency
    unchanged; spans carry the verdict.
  - gateway: 403 on every request; no errors; latency drops (no LLM call).
  - mock_llm: request rate falls to about 0.
  - redis: unchanged.
  - client: about 100% 403, no errors.
- **Misleading signals:** no errors anywhere. mock_llm traffic drop could be read as a
  mock_llm problem. Client view is the same as F5. Distinguishing signals: checker up
  and answering, checker verdict counter for "block" rising, checker spans present
  with verdict "block".
- **Note:** no config version metric or change log is given to RCA methods in the
  initial setup (see DECISIONS.md D-027).
