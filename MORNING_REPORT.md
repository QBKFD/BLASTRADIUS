# Morning report: night plan 2, 2026-11-30 to 12-01

Unattended run per NIGHT_PLAN.md (night plan 2). Times are Europe/Warsaw. Server
deploy@62.83.151.184 (shared with the Coach backend; D-157 rules followed, nothing
of it touched). Step log: NIGHT_LOG.md (local). Decisions: DECISIONS.md D-165 to
D-167. The previous morning report (night 1) is in git history.

## Summary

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

## Task 1: owner review 7 deployed

- d2deba5 (D-163 whitelist guard, D-113 accepted, D-164 reset proxy check) was
  committed, pushed and pulled on the server. The guard and runner tests pass on
  the server (30), the full suite too (323 then; 329 now).

## Task 2: dev recordings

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

## Tasks 3 and 4: tuning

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

## Task 5

Nothing frozen. The LLM method was not touched.

## Surprises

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

## NEEDS JAKUB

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

## What's next

Your decisions on NEEDS JAKUB 2 and 3 first: both change what the dev runs can
tell. If the recording changes (item 3), the dev runs would need re-recording
before tuning again. No freeze, no test runs, LLM method untouched.
