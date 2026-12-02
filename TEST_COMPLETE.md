# Test set recording: stopped at the deadline, 92 of 140 runs

The batch did not record all 140 planned runs. It stopped at the owner's
deadline (2026-12-02T06:00Z) after 92 runs, as expected when it started at
18:09Z (about 93 fit at the dev pace). Nothing was scored and no LLM was called.

## Batch

- Code: tag `v0.1-freeze` (main aee6718), server checkout clean (D-170, D-171).
- Label test, order seed 20001 (D-030), schedule of 140 runs written to
  `recordings/test/.schedule/seed-20001.json` before run 1 (on the server).
- Same settings as the dev set: 30 rps (D-155), F3 8.55 rps (D-110).
- Planned: 20 per fault F1 to F6 and 20 controls.

## Result

| | F1 | F2 | F3 | F4 | F5 | F6 | Control | Total |
|---|---|---|---|---|---|---|---|---|
| Recorded | 15 | 14 | 14 | 10 | 10 | 15 | 14 | 92 |
| Planned | 20 | 20 | 20 | 20 | 20 | 20 | 20 | 140 |

- 92 of 92 runs ok and injection verified. All post-run checks healthy, no
  recovery window cut short. The 24 container restarts are the ones F2 and F5
  require (14 + 10).
- Reset failures: 0. Reruns: 0. Runs dropped: 0.
- Time range (incident times): 2026-12-01 18:11:54Z to 2026-12-02 05:50:21Z.
  Mean spacing 461 s per run (dev set: 456 s).
- The runner stopped before run 93 (F2) because it would have ended after the
  deadline. Runs 93 to 140 of the schedule were not started and their seeds are
  unused.
- One false start at 18:08Z: `uv` was not on the non-interactive PATH, nothing
  ran and no seed was used (log `recordings/test/batch-20001-uv-path.log`).
- Size on the server: 425 MB under `recordings/test/`.

## Open

- The class counts are unequal (10 to 15 per class) because the schedule is a
  seeded shuffle cut at run 92. The runner cannot resume a stopped schedule.
  Finishing the remaining 48 runs needs either a resume option (start at
  schedule index 93 with the same seed) or a decision to score the 92 as the
  test set.
- The server lock is free; the batch process has exited.
