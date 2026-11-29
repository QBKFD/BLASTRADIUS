# Day report: owner review 5 tasks, 2026-11-29

Times are Europe/Warsaw. Stopped before any dev recording, as asked. Every
decision is in DECISIONS.md (D-119 to D-121, D-155 to D-157); the step log with
numbers is DAY_LOG.md (local, not committed).

## Summary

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

## Load headroom (D-121, D-155)

| Candidate | Run | Gateway throttled (fault window) | Throttled periods | Lag p99 | Trace completeness | OOM or restart | Result |
|---|---|---|---|---|---|---|---|
| 30 rps | F3 r_4325a2c5d20e76d1 | 4.85% (5.9 s of 120.8 s) | 9.86% | 3.91 ms | 1.0 | none | pass |
| 30 rps | F4 r_9e9e545b5502313e | 2.25% (2.7 s of 120.9 s) | 6.04% | 4.47 ms | 1.0 | none | pass |

20 rps was not run (30 is the highest candidate and passed). The throttled-periods
share for F3 (9.86%) is close to 10%; the rule uses throttled time.

## Debug runs at 30 rps (D-120 incident time, D-119 limits, 200 ms Redis timeout)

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

## Symptoms that differ from FAULTS.md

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

## Baselines (30 rps, seed 100, Redis timeout 200 ms; D-156)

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

## Merge and pipeline check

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

## Update: owner review 6 (15:20 to 15:50)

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

### Proposed (not done): pre-run proxy check
A stall that outlasts a run would leak into the next run's settle phase and
baseline. The reset could probe each Toxiproxy proxy (connect, send, expect an
answer within 1 s) and wait, or fail the run, until all answer. This adds a step
to the harness, so it waits for you.

## NEEDS JAKUB

1. D-112 and D-113 (what the recordings hold; recording window and manifest
   extras; stopped-container rows in docker_stats.csv). Blocks the dev recordings.
2. Decided (owner review 6): F2/F5 kept as injected, stall documented, D-158
   instrumentation fix; F4 symptoms revised; memory rule D-159; fault window D-160.
3. New: the pre-run proxy check proposed above (the stall can outlast a fault).
4. CLAUDE.md was created for the shared-server rule (D-157); the Coach domain is
   left out because this repository is public.

## What's next

Stopped here as asked. Next: your decision on D-112 and D-113 (and on the proposed
proxy check), then the dev recordings.
