# Morning report: branch rca-methods, night run 2026-11-29

Unattended run from NIGHT_PLAN.md (T2). No ssh, no server, no Docker, no paid API
call, no push, no merge. DECISIONS.md not touched; decisions are D-147 to D-154 in
DECISIONS.md, all before results. Nothing below uses a recording of the real
system; all tests run on synthetic recordings.

## What was built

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

## Tests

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

## New decisions (all before results)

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

## NEEDS JAKUB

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
