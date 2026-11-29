# Morning report: night run of 2026-11-28 to 29

Unattended run per NIGHT_PLAN.md. Times are Europe/Warsaw. Server:
deploy@62.83.151.184. Full step log with numbers: NIGHT_LOG.md (local, not
committed). Every decision is in DECISIONS.md (D-100 to D-117).

## Summary

**Shared server (D-157, added 2026-11-29):** The server is shared with the owner's Coach backend (its public domain is not
recorded here because this repository is public). Caddy must stay on (it serves
the Coach backend), and SSH must stay at `PermitRootLogin prohibit-password`.
Never change Caddy, ufw, SSH settings, `/etc/coach-backend`, `/opt/coach-backend`
or the coach-backend services. Host port 8000 belongs to the Coach backend.
Task 1 below was wrong for this server and has been undone by the owner.

- Stage 2 code is written, tested (172 unit tests) and was exercised on the
  server: Docker control, F1 to F6 and the control, the runner (reset, load,
  inject, confirm, hold, revert, confirm, export) and a recorder that follows
  RECORDING_FORMAT.md.
- Debug runs: F1, F2, F5, F6 and the control behave as FAULTS.md expects and
  leave the stack healthy. **F3 and F4 do not**: at 40 rps both overload the
  gateway (F4 first the checker), and twice toxiproxy was OOM-killed at its
  128m limit, which cut all traffic. They need owner decisions (NEEDS JAKUB 1,
  9, 11) before any dev or test run.
- Baseline: session 1 PASS (50 ms Redis timeout), session 2 FAIL on the Redis
  rule (0.177%), rule D-103 applied (timeout 200 ms), session 2b PASS with 0
  Redis-step 503s, session 3 (11:00) PASS with 4 (0.017%). CPU steal stayed at
  or below 2%.
- Fixed on the way: a Jaeger OOM (D-115), a `docker top` incompatibility
  (D-116) and the F4 stress-ng abort (D-118).

## What ran

| Task | State | Commits |
|------|-------|---------|
| 1. Caddy off, PermitRootLogin no | done (23:30); **superseded by D-157** (wrong for this shared server; the owner restored PermitRootLogin prohibit-password on 2026-11-29 11:14; Caddy must stay on) | 77baaec |
| 2. Housekeeping, calibration, capacity, baseline session 1, sessions 2 and 3 scheduled | done | db721d4, 40ed58a, 7c13183, a0aa7f7, ae9a3aa |
| 3. Stage 2 code (docker control, faults, runner, recorder) | done | 7f54c73, 7888757, 52e90e6, 107fba3 |
| 4. Debug runs F1 to F6 plus control | done; F3 and F4 misbehave | 94ba085 | ecadb2c, a85700c, 3e036b6, c4d1495, a9c356f |
| 5. This report | done | see git log |

## Numbers

### Checker calibration (D-106)
- cpu_iterations 4000; median server-side /classify 5.060 ms, p95 7.047 ms.

### Capacity (D-107)
| Step rps | p95 ms | 5xx or unanswered | Lag p99 ms | Saturated |
|---|---|---|---|---|
| 5 | 757.1 | 0.000 | 3.5 | no |
| 10 | 674.9 | 0.000 | 2.3 | no |
| 20 | 668.7 | 0.000 | 3.6 | no |
| 40 | 714.0 | 0.0038 (9) | 3.3 | no |
| 80 | 31999.1 | 0.518 | 686.5 | p95, 5xx, lag |

Load rate 40 rps (50% of 80, rounded down). 40 is also the highest step that
did not saturate; see NEEDS JAKUB 1.

### Baseline sessions (40 rps, seed 100, 10 min scored)

| | Session 1 | Session 2 | Session 2b | Session 3 |
|---|---|---|---|---|
| Start | 28 Nov 23:47 | 29 Nov 05:00 | 29 Nov 05:13 | 29 Nov 11:00 |
| Redis timeout | 50 ms | 50 ms | 200 ms | 200 ms |
| Result | PASS | FAIL (Redis rule) | PASS | PASS |
| Redis-step 503 | 21 / 23763 = 0.088% | 42 / 23763 = 0.177% | 0 / 23763 | 4 / 23763 = 0.017% |
| Trace completeness | 1.00000 | 1.00000 | 1.00000 | 1.00000 |
| Loadgen lag p99 ms | 3.50 | 3.84 | 3.45 | 4.39 |
| Gateway span p50/p95/p99 ms | 323.73/708.44/974.82 | 330.70/723.37/992.74 | 321.98/706.68/972.82 | 339.14/744.50/1036.93 |
| Checker span p50/p95/p99 ms | 5.55/9.96/16.73 | 6.10/11.71/23.31 | 5.43/9.59/16.32 | 6.51/13.74/28.32 |
| mock_llm span p50/p95/p99 ms | 303.27/684.34/948.80 | 303.71/686.51/953.34 | 302.94/684.02/948.61 | 303.76/686.51/951.27 |
| CV per-minute p95, gateway / checker / mock_llm / Redis client | 0.018 / 0.073 / 0.021 / 0.156 | 0.028 / 0.067 / 0.020 / 0.201 | 0.024 / 0.032 / 0.021 / 0.110 | 0.045 / 0.150 / 0.024 / 0.385 |
| Steal mean / max | 0.002% / 1% | 0.005% / 1% | 0.000% / 0% | 0.077% / 2% |
| Total RAM peak (docker stats) | 907.3 MiB | 910.7 MiB | 874.7 MiB | 813.2 MiB |

Session 3 is the noisiest of the passing sessions (gateway p99 +64 ms against 2b,
Redis client span p99 41.4 ms against 18.0, CV of per-minute p95 higher for every
service, host idle 61.4% against 67.4%); steal stayed at or below 2%.

Session 1 ran with toxiproxy at 64m (peak 96.7% of it), without the server lock,
and with a Jaeger that had been filling since 22:01. Sessions 2 and 2b ran with
toxiproxy 128m (D-108) and a freshly restarted Jaeger (D-115).

## Debug runs (label "debug", recordings/debug/ on the server; never for tuning or results)

Load 40 rps, F3 R = 11.4 rps (D-110). Each run: reset (with a Jaeger restart),
settle 30 s, baseline 120 to 150 s, fault 120 s, recovery at least 60 s. Checks
are FAULTS.md's expected symptoms as code (`scripts/expectations.py`, written
before the runs, except that F1's first run had already failed in export).

| Fault | Run | Redis timeout | Runner | Checks | Notes |
|---|---|---|---|---|---|
| F1 | r_fc9fa5cffa1f5872 | 50 ms | export failed | - | Jaeger OOM-killed during export (D-115); incomplete |
| F1 | r_e58d5ce3f5b05725 | 50 ms | ok | 12/12 | client 502 94.9%; mock_llm 503 on 100%, p50 307 -> 1 ms |
| F2 | r_4e56944c946cc48e | 50 ms | ok | 11/11 | client 503 100%; 4333/4342 Redis spans with error |
| F3 | r_dd009a93162b93a5 | 50 ms | ok | 11/12 | gateway at CPU cap; 13.8% Redis-step 503; loadgen lag p99 168 ms; 40 s congestion after revert |
| F4 | r_20a3604c603f4ab5 | 50 ms | crashed in verify | - | `docker top -o args` (D-116); stress-ng had not started anyway (D-118) |
| F4 | r_3389efd2ab31b0ef | 200 ms | not verified | - | stress-ng aborted at once (D-118); no load applied, correctly recorded |
| F5 | r_addf4eb9915c8d3f | 200 ms | ok | 13/13 | client 403 100%; no checker spans; up{checker}=0 in 22/22 samples |
| F6 | r_e522846b73484e49 | 200 ms | ok | 11/11 | client 403 100%; checker up, 100% "block" verdicts |
| control | r_ca7dab72947467ff | 200 ms | ok | 8/8 | no 5xx in any window |
| F3 | r_535c939da3630ed0 | 200 ms | not ok | 6/12 | toxiproxy OOM-killed 60 s into the fault; all traffic failed until the next reset |
| F1 | r_58446cc6c074a1d3 | 200 ms | ok | 12/12 | as the 50 ms run |
| F2 | r_991304d7633933e8 | 200 ms | ok | 11/11 | client p50 206 ms; only 40% of Redis spans with error |
| F4 | r_71ff6dd391127cac | 200 ms | not ok | 5/10 | D-118 fix: injects (checker CPU 100%); after about 70 s overload, toxiproxy OOM-killed at 115 s |

Every completed run had trace completeness 1.00000, except the two runs that lost
toxiproxy (F3 0.58554, F4 0.73029, both flagged). Revert confirmation times: F1 9 to 18 ms, F2 0.8 s, F3 35 to
57 ms, F5 6.3 s (health check), F6 12 ms.

## Misbehaving faults

1. **F3 (llm_rate_limit_429) overloads the system at 40 rps.** The injection and
   revert are correct (mock_llm returns 429, the gateway retries up to 3
   attempts), but the gateway sits at its 1.0 CPU cap for most of the fault.
   - At 50 ms Redis timeout: 13.8% Redis-step 503s (a signal that points at
     Redis), gateway p95 6.4 s (FAULTS.md: up to about +2 s), load generator lag
     p99 168 ms (limit 50 ms), and a 40 s congestion after the revert (client p95
     up to 17 s, max 30 s).
   - At 200 ms: toxiproxy was OOM-killed at 128m 60 s into the fault and the
     stack was unusable until the next reset.
   F3 test runs would not be clean as configured. Not redesigned.
2. **F4 (checker_cpu_pressure) never applied load before D-118.** stress-ng
   aborted at once as the non-root container user. Fixed with `--temp-path /tmp`
   and checked by hand (checker at 98.7% CPU).
   The debug run with the fix (r_71ff6dd391127cac) behaved as FAULTS.md expects
   for about 70 s (checker CPU 100 to 106%, client p50 347 -> 430 to 530 ms, no
   errors), then queueing in front of the checker overloaded the gateway and
   toxiproxy was OOM-killed at its 128m limit. The checker span p50 rose only
   x1.4 because queueing happens before the span starts.
5. **Toxiproxy dies when the system slows down.** OOM-killed twice at 128m (F3,
   F4). Every request goes through it, so its death looks like a total outage
   and hides the injected fault. Session 2b, with no fault, already peaked at
   100.4 of 128 MiB.
3. **F2 evidence changed with the 200 ms timeout.** Only 40% of the Redis client
   spans carry an error status (99.8% at 50 ms) and client latency is about
   206 ms instead of about 12 ms. FAULTS.md's F2 symptoms assume the 50 ms
   timeout.
4. **F2 and F5 start before the incident time.** The fault is in effect from the
   docker command; confirmation comes 0.8 to 1.1 s later, so 25 to 40 failing
   requests fall before the incident time given to RCA methods.

## Fixes made during the night (all logged)

- D-115: Jaeger OOM-killed at 768m during the first debug export (it held about
  50,000 traces). The reset now restarts Jaeger before every run; Jaeger was also
  restarted before sessions 2, 2b and 3.
- D-116: `docker top -o args` fails on Docker 29; now `-o pid,args`. An error in
  inject or verify now reverts the fault at once (the first F4 attempt left
  stress-ng to end on its own timeout).
- D-117: rule D-103 applied after session 2: gateway Redis timeout 50 ms ->
  200 ms, session 2 run again as 2b.
- D-118: F4's stress-ng aborted as the non-root container user; `--temp-path /tmp`.
- Toxiproxy OOM after F3 (09:22) and F4 (09:48): the next reset started it after
  F3; after F4 it was started by hand and gateway, loadgen and Jaeger restarted
  before session 3 (09:54, smoke test passed).

## NEEDS JAKUB

1. **Load rate.** The capacity grid has no step between 40 and 80 rps (D-107); 40
   is the highest unsaturated step. F3's behaviour suggests the headroom at 40
   rps is small. Keep 40, rerun capacity with finer steps, or lower the rate.
2. **Redis timeout (D-103, D-117).** Session 2 tripped the rule (0.177%); the
   timeout is now 200 ms and session 2b passed with 0 Redis-step 503s. Session 1
   ran at 50 ms. Repeat session 1 at 200 ms so the sessions match?
3. **D-103 wording.** The rule was not in DECISIONS.md although the brief called
   it logged; it was logged before results on 2026-11-28. Please confirm.
4. **Toxiproxy 128m (D-108).** Done per your 00:05 change; gateway and loadgen were
   also restarted, beyond "recreate only toxiproxy". 128m was not enough under F3
   at 200 ms (item 9).
5. **Session 1 single 502.** A mock_llm client span ended in error after 18.6 ms
   with no HTTP status and no mock_llm server span; likely a reused keep-alive
   connection closed by the server. 1 in 22595 LLM calls. Not acted on.
6. **Steal threshold (D-028)** not fixed; it needs all three sessions. Steal was
   at most 1% all night.
7. **Jaeger memory (D-115).** max_traces 50,000 does not fit 768m (Jaeger was
   OOM-killed). Interim: Jaeger restarted before every run and before sessions 2,
   2b and 3. Decide: lower max_traces (about 25,000) or raise mem_limit. Session
   1 ran with a Jaeger filling during it, later sessions with a fresh one.
8. **F2 and F5 incident time is 0.8 to 1.1 s late** (Misbehaving 4). Keep the
   confirmation as the incident time (FAULTS.md), or use the issue time for these.
9. **F3** (Misbehaving 1). Options: higher R or fewer retries, higher CPU caps for
   gateway and loadgen (and a higher toxiproxy mem_limit), or a lower load rate.
10. **F2 at 200 ms** (Misbehaving 3). Update FAULTS.md's F2 symptoms, or have the
    gateway mark a timed-out Redis span as an error.
11. **Toxiproxy memory** (Misbehaving 5). Raise its mem_limit (for example 256m,
    still within the 3 GB budget) or cap connections. F4 also overloads the
    checker after about 70 s at 40 rps (with items 1 and 9).
12. **Proposed decisions to review:** D-109 to D-118.

## What's next

1. Owner decisions on items 1, 2, 7, 9 and 11; they change the setup, so they come
   before any dev run.
2. One clean F3 and F4 debug run after those changes.
3. Stage 2 review, then enable `--label dev` in the runner (D-111) and record the
   21 dev runs.
4. Check the recordings with the rca-methods loader (RECORDING_FORMAT.md, D-147)
   before dev runs; the format was followed but not yet read back by the loader.
