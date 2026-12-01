# Morning report: branch llm-method, night run 2026-11-30 to 2026-12-01

Unattended run from NIGHT_PLAN.md (night plan 3, T2). Nothing run on the server,
no lock taken, ../BLASTRADIUS not touched, nothing pushed or merged, nothing
frozen. Step log with all numbers: NIGHT_LOG.md (local, not committed).

## Timeline

- 23:00 to 03:32: waited for T1. T1's log went quiet after dev run 4 (23:36);
  its Claude process had stopped, but the batch on the server ran on.
- 03:37: T1 logged "35 dev runs recorded" (5 per fault F1 to F6, 5 controls, all
  verified).
- 03:46: copied recordings/dev (35 runs, 161 MB) and recordings/debug (24 runs,
  115 MB) read-only. No test data exists on the server; none fetched.
- 03:52 smoke test, 03:54 token measurement, 03:56 D-168 written, 04:11 tuning
  done.

## What was done

| Task | Commit | Result |
|---|---|---|
| Branch | (fast-forward) | llm-method had no own commits; fast-forwarded to main 624d42a so it starts from current main (D-165 to D-167 included). |
| Runner | `f365727` | `scripts/llm_dev.py`: smoke, tokens and (later) tune commands; key from .env, never printed; every call through `BudgetGuard` with cap EUR 1.50. |
| 2 Smoke test | `26f94bd` (ledger) | 3 debug runs (F1, F5, control), full view, Haiku: summary, call, parse and score all worked on all 3. Scores written to file and not read (D-111). One full prompt is in NIGHT_LOG.md. |
| 3 Tokens | `152c50a` (ledger) | 5 dev runs per model, see below. Cost plan fits the cap. |
| 4 Procedure | `a43ef80` | D-168 written before any LLM dev answer was read or scored. |
| 5 Tuning | `f3ad727`, `a527738` | V2 (baseline + span trees) chosen. |

Tests: 338 passed, 1 deselected (server smoke). `ruff check` and `ruff format
--check` clean.

## Token measurement (task 3)

Full view, cut 120 s, baseline prompt (V1), standard API, effort low,
max_tokens 8000. Runs: first dev run of control, F1, F2, F4, F5.

| Model | Input mean (max) | Output mean (max) | Thinking | EUR per call, standard / batch |
|---|---|---|---|---|
| Haiku 5.5 | 4,112 (4,337) | 47.6 (55) | 0 | 0.000478 / 0.000239 |
| Opus 5.5 | 4,112 (4,337) | 89.0 (105) | 0 | 0.020049 / 0.010025 |

The live API accepts the D-154 request shape (`output_config` with effort and
json_schema format), and `count_tokens` accepts `output_config`. This answers
question 9 of the last morning report.

## Prompt tuning (task 5, D-168)

Haiku 5.5, all 35 dev runs, full view, cut 120 s, one call per variant and run.

| Variant | Top-1 comp (95% CI) | Top-3 comp | Top-1 pair | Top-3 pair | False alarms /5 | Parse failures | Input mean | Output mean | EUR |
|---|---|---|---|---|---|---|---|---|---|
| V1 baseline | 29/30 (0.83-0.99) | 29/30 | 27/30 | 28/30 | 2 | 2 | 4,169 | 71 | 0.0174 |
| **V2 + span trees** | **30/30 (0.89-1.00)** | 30/30 | 28/30 | 30/30 | 0 | 0 | 4,982 | 88 | 0.0209 |
| V3 + table | 28/30 (0.79-0.98) | 28/30 | 25/30 | 26/30 | 1 | 2 | 5,478 | 75 | 0.0225 |

- Chosen: V2, by rule (1). Prompt sha256 `feab43fa...0983` (full value in the
  log). The app-only view will use V2 (D-168); no app-only dev calls were made.
- The split 30 / 29 / 28 comes from the strict parser, not localisation. All
  4 parse failures are answers with a valid top-1 and a lower candidate like
  gateway/none, which D-153 rejects. Three of them were fault runs with the
  correct top-1 component. Counted on top-1, all three variants would be 30/30.
- Top-1 pair: F1 is the weak fault in all variants (2 or 3 of 5).
- Dev accuracy is not a result: same 35 runs as the D-167 tuning, small
  selection bias, wide intervals.

## Spend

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

## New decision

- **D-168 Prompt tuning procedure** (owner rules from the night plan; details
  proposed; written before results). Three variants, Haiku, 35 dev runs, full
  view; selection by top-1 component accuracy, then false alarms, then mean
  input tokens, then variant order.

## NEEDS JAKUB

1. **Parser vs schema (D-153).** The JSON schema allows a real component with
   fault type "none"; the parser then rejects the whole answer. This decided
   tonight's ranking. Options: keep; encode the pairing in the schema (anyOf),
   so structured output cannot produce it; or keep the valid candidates before
   the first invalid one. Any change comes after seeing dev results and needs
   a new entry.
2. **D-168 reading.** I read "plus span trees, plus per-service before/after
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
