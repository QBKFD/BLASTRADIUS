# Recording format

The files of one experiment run, as written by the stage 2 recorder and read by
the RCA loader (`src/blastradius/rca/recording.py`). Layout and views are in
PLAN.md ("Recording layout", "RCA views"). Decision: D-147 in DECISIONS.md.
Status: proposed on branch `rca-methods`, 2026-11-29, before results.

```
recordings/<run_id>/
  manifest.json       run metadata, phase marks, recording checks
  incident.json       incident time given to RCA methods
  traces.jsonl.gz     one trace per line
  metrics.json.gz     raw Prometheus samples
  host_vmstat.csv     vmstat 1 s, named columns
  docker_stats.csv    one row per container per sample, stopped ones included
  requests.csv.gz     loadgen per-request log
  ground_truth.json   injector output (FAULTS.md); in no RCA view
  injector.log        in no RCA view
```

## Timestamps

- Every timestamp in a CSV file and in `manifest.json` is unix seconds as a
  float (UTC, single host clock), for example `1798761753.412`.
- `incident.json` and `ground_truth.json` use ISO 8601 UTC with a `Z` suffix and
  microseconds, as in FAULTS.md: `2027-01-01T00:02:33.412000Z`.
- Spans keep OTLP nanoseconds (`startTimeUnixNano`, `endTimeUnixNano`, strings).

## manifest.json

```json
{
  "run_id": "r_3f482d071198aa87",
  "git_sha": "<sha>",
  "image_digests": {"gateway": "sha256:...", "jaeger": "sha256:..."},
  "config_hashes": {"compose.yaml": "<sha256>", "prometheus.yml": "<sha256>"},
  "seeds": {"load": 123, "llm_latency": 0},
  "load_rps": 10,
  "scrape_interval_s": 5.0,
  "loadgen_timeout_s": 15.0,
  "phases": {"run_start": 1798761600.0, "settle_end": 1798761630.0, "export_end": 1798761960.0},
  "trace_completeness": {"traces": 3291, "loadgen_requests": 3300, "ratio": 0.99727,
                         "threshold": 0.99, "below_threshold": false},
  "flags": []
}
```

- `phases` marks only the start of the recording, the end of the settle phase
  and the end of the export window. It does not mark the fault phase: the fault
  start is in `incident.json`, everything else about the fault is in
  `ground_truth.json`.
- The manifest is not an RCA view. The loader reads exactly two fields from it,
  `phases.settle_end` and `loadgen_timeout_s`, and puts nothing else into a view.
  The manifest must not contain a fault ID, fault name, component or fault type.
- `trace_completeness`: `traces` = distinct trace IDs in `traces.jsonl.gz` that
  contain a gateway server span; `loadgen_requests` = loadgen rows with status
  other than `overflow` (rows that were sent). `ratio` = traces /
  loadgen_requests. If the ratio is below 0.99, `below_threshold` is true and
  `flags` contains `"trace_completeness_below_0.99"`. A flag is reported with the
  run; it does not exclude the run (D-024, design rule 6).

## incident.json

```json
{"incident_time": "2027-01-01T00:02:33.412000Z"}
```

The injector's `inject_issued_at` for fault runs (D-120; it was
`inject_confirmed_at`), the placebo time for control runs. Nothing else is in this
file.

## traces.jsonl.gz

- Gzip text, one trace per line, each line a Jaeger api_v3 response for that
  trace (`GET /api/v3/traces/{trace_id}`): `{"result": {"resourceSpans": [...]}}`,
  OTLP JSON. No trace appears on two lines.
- The recorder pages: it lists trace IDs with `/api/v3/traces` per service over
  sub-windows of the run window small enough that no sub-window hits
  `query.num_traces`, takes the union of IDs, then fetches each trace once.
- The loader also accepts a bare `{"resourceSpans": [...]}` per line, reads span
  kind and status code as ints or enum names, and drops a (trace ID, span ID)
  seen twice. These are tolerances, not part of the format.

## metrics.json.gz

- Raw samples, not `query_range`. The recorder runs instant queries with a range
  selector, for example
  `GET /api/v1/query?query={__name__=~".+"}[300s]&time=<t>`, which return every
  stored sample in (t - 300 s, t] at its real scrape timestamp
  (`resultType: "matrix"`). Consecutive windows cover the run with no overlap.
- The file is a gzip JSON list of those responses, in time order:
  `[{"status": "success", "data": {"resultType": "matrix", "result": [...]}}, ...]`.
  Each result item is `{"metric": {"__name__": ..., labels}, "values": [[ts, "value"], ...]}`.
  A single response instead of a list is also read.
- Why: `query_range` evaluates at every step with the 5 min lookback, so a series
  whose target was killed can be carried forward at its last value. Raw samples
  have no such fill: a stopped series is a gap.
- Counters are raw values. The loader computes increments; a drop is a counter
  reset; a series first seen more than 1.5 scrape intervals after its job's
  first sample started from zero (D-130).
- All series are exported, including `up` and `scrape_*`. The app-only view keeps
  only series with `job` in {gateway, checker, mock_llm}, without `up` and
  `scrape_*` (D-132).

## host_vmstat.csv

- Header `ts,r,b,swpd,free,buff,cache,si,so,bi,bo,in,cs,us,sy,id,wa,st` (plus
  `gu` if the host's vmstat prints it). `ts` is the time the line was read.
- One row per second. The first vmstat line (averages since boot) is dropped.
- Full view only.

## docker_stats.csv

- Header `ts,container,state,cpu_pct,mem_bytes,mem_limit_bytes,mem_anon_bytes`
  (v0.2; v0.1 recordings have no `mem_anon_bytes` column, and the loader treats
  it as empty).
- One row per container per sample (every 2 s), for every container of the
  compose project, running or not. `container` is the compose container name
  (`blastradius-checker-1`). `state` is the Docker state (`running`, `exited`,
  `restarting`, ...).
- For a container that is not running, `cpu_pct`, `mem_bytes`,
  `mem_limit_bytes` and `mem_anon_bytes` are empty.
- `mem_bytes` is `docker stats` memory, which includes page cache and
  reclaimable kernel slab (D-168, D-174). `mem_anon_bytes` is the `anon` field
  of the container's cgroup v2 `memory.stat`, read in the same sample (D-175).
  When a recording has `mem_anon_bytes`, the methods' memory feature
  (`d_mem_frac`) is `mem_anon_bytes / mem_limit_bytes`; otherwise it is
  `mem_bytes / mem_limit_bytes` as in v0.1.
- `cpu_pct` is percent of one core, as `docker stats` prints it (100 = one full
  core; the checker's cap is `cpus: 1.0`, so its maximum is about 100).
- Full view only.

## requests.csv.gz

- The loadgen log as written by `loadgen.runner.write_records`: columns
  `request_id, planned_ts, sent_ts, latency_ms, status, client_id, prompt_id,
  prompt_label`. Both views drop `prompt_id` and `prompt_label`.

## Cuts (evidence windows)

A view cut at time T (incident time + 15, 30, 60 or 120 s) holds what an observer
could have seen by T:

- spans whose end time is at most T (cut by span end);
- metric, docker stats and vmstat samples with timestamp at most T;
- loadgen rows visible by T, where a row becomes visible at
  - `sent_ts + latency_ms` for an HTTP status or an `error:<type>` status,
  - `sent_ts + loadgen_timeout_s` for a `timeout` status (from the manifest,
    15 s by default), whatever latency was logged,
  - `planned_ts` for `overflow` (never sent).

## Settle phase

The recording starts at `phases.run_start` and includes the 30 s settle phase,
whose end is `phases.settle_end`. The view carries `settle_end`. Methods clip
their baseline window so it never starts before it. If the manifest has no
`settle_end`, the baseline is clipped only at the start of the data.

## Topology description

Every RCA method gets the same topology description with the view: components,
call edges, the Prometheus job per component and the Toxiproxy port-to-component
map that identifies the callee of a client span
(`src/blastradius/rca/topology.py`). This includes the LLM method, which gets it
as text in its prompt. It contains no fault information.
