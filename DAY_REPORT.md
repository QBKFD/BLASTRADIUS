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

## NEEDS JAKUB

1. D-112 and D-113 (what the recordings hold; recording window and manifest
   extras; stopped-container rows in docker_stats.csv).
2. F2 and F5 toxiproxy stall (above): choose a fix or keep it.
3. F4 symptom size (above): keep FAULTS.md's "about 3 times", or reword it.
4. D-119: the sum of mem_limit values is now 3456m, above "whole stack under
   ~3 GB" if that means limits; measured peak use is 0.78 to 0.91 GB.
5. D-120: the scored fault window in FAULTS.md still starts at the confirmation,
   and the 120 s hold still counts from it; only the incident time moved.
6. CLAUDE.md was created for the shared-server rule (D-157); the Coach domain is
   left out because this repository is public.

## What's next

Stopped here as asked. Next would be your decisions on items 1 to 3, then one
debug run each for F2 and F5 if the injection changes, then the dev recordings.
