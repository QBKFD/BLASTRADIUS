# BLASTRADIUS v0.2 design proposal

Status: proposal, 2026-12-02, updated with the owner's answers (D-175, D-177,
D-179).
Built on branch `v02` (D-176); nothing
here is recorded. Every choice below becomes a DECISIONS.md entry, marked owner or
proposed, before any v0.2 recording (see "Preregistration plan"). Numbers marked
"estimate" are planning figures, not measurements.

## Goal

v0.1 hit the ceiling: rules, statistical and Haiku 5.5 named the right component in
78 of 78 test fault runs (full view, 120 s). The system is shallow (the gateway
calls every other service directly) and every fault is loud at the component that
has it. v0.2 makes RCA harder by putting distance between the cause and the
symptoms, not by adding size:

- the cause sits 2 or 3 calls below the entry point;
- retries, timeouts and fallbacks hide or move the symptoms;
- one shared dependency spreads one fault across several callers;
- an async worker shows faults only as queue lag;
- faults come in grades, some small enough to be near the noise;
- controls include decoys that look like incidents and are not.

The scope stays the same: localisation, not detection. The incident time is given.

## Topology

10 containers: 6 in the system under test, 4 harness containers.

```
                                   (sync request path)
loadgen --> gateway --+--> redis                 rate-limit INCR (fail open), XADD audit event
                      |
                      +--> checker --> retriever --> redis     embedding cache GET/SET
                      |                    |
                      |                    +-- cache miss or Redis error: compute embedding (CPU)
                      |
                      +--> mock_llm                answer (retries on 429 and 503)

                                   (async path)
worker <-- redis stream (XREADGROUP)
worker --> mock_llm      one-line audit summary of the answer
worker --> retriever     index the summary (retriever writes to redis)
worker --> redis         XACK, store result

Every arrow between services goes through its own Toxiproxy proxy (9 proxies).
gateway, checker, retriever, mock_llm, worker --OTLP--> Jaeger
Prometheus scrapes gateway, checker, retriever, mock_llm, worker
```

| Container | Role | mem_limit (proposed) | cpus |
|---|---|---|---|
| gateway | entry point, orchestrates | 256m | 1.0 |
| checker | prompt classifier, asks the retriever for similar known attacks | 256m | 1.0 |
| retriever | embeddings and similarity search, cache in Redis | 256m | 1.0 |
| mock_llm | Messages API subset with fault modes (as v0.1) | 256m | 0.5 |
| redis | shared: rate limit, embedding cache, audit queue (Redis Streams) | 128m | 0.5 |
| worker | async audit consumer | 192m | 0.5 |
| loadgen | open-loop Poisson load (as v0.1) | 256m | 0.5 |
| toxiproxy | one proxy per edge | 256m | 0.5 |
| jaeger | in-memory traces, restarted before every run (D-115) | 1536m | 1.0 |
| prometheus | 5 s scrape | 512m | 0.5 |
| **total** | | **3904m** | |

The total stays under the 4 GB rule (D-159). Jaeger `max_traces` drops from 25,000
to 15,000: one run at 30 rps produces about 11,000 traces (estimate: about 370 s of
load), Jaeger is restarted before each run, and a v0.2 trace has about twice the
spans of a v0.1 trace (estimate), so fewer traces of larger size fit the same
memory. The worker continues the request's trace (its consume span is a child of
the gateway's XADD producer span), so there is one trace per request.

Call depth: loadgen to gateway to checker to retriever to redis is 4 hops (3 below
the entry point). Redis is shared by gateway, retriever and worker. The retriever
is shared by checker and worker. mock_llm is shared by gateway and worker.

### Timeouts, retries and fallbacks

These are what move symptoms away from the cause. Values are starting points,
fixed in DECISIONS.md after the debug runs and before dev recording.

| Edge | Timeout | Retry | On failure |
|---|---|---|---|
| loadgen to gateway | 10 s | none | logged by loadgen |
| gateway to redis (INCR) | 200 ms (D-117) | none | **fail open**: request allowed, span ERROR |
| gateway to redis (XADD) | 200 ms | none | audit event dropped, span ERROR, request continues |
| gateway to checker | 1 s | none | fail closed: 403 (as v0.1) |
| checker to retriever | 300 ms | 1 | **fallback** to keyword-only score; span attribute `checker.degraded=true` |
| retriever to redis | 100 ms | none | **fallback**: compute the embedding (CPU), skip cache write |
| gateway to mock_llm | 5 s per attempt | 429 up to 2 (Retry-After up to 1 s), **503 once** | 502 to the client |
| worker to redis | XREADGROUP block 1 s | backoff 1 s | queue waits |
| worker to mock_llm | 10 s | 429 and 503 up to 3, exponential backoff | message left pending, retried later |
| worker to retriever | 1 s | 2 | message left pending |

Consequences, by design:
- Redis down no longer gives gateway 503s. It shows as retriever latency and CPU
  (every lookup misses the cache), gateway INCR and XADD span errors, and a
  stalled worker.
- A slow or broken retriever shows mostly at the checker: degraded verdicts and
  latency up to about 600 ms, not errors.
- mock_llm 503s at 5% reach the client at about 0.25% (one retry); the main sign
  is extra mock_llm calls and error spans below the gateway.
- The retriever's embedding cost is calibrated (as the checker was, D-101) so that
  a 100% cache-miss rate uses about 60 to 80% of its CPU cap at the load rate.

## Fault catalog

Labels use the v0.1 vocabulary (FAULTS.md). Components gain `retriever` and
`worker`: {gateway, checker, retriever, mock_llm, redis, worker, none}. Fault
types are unchanged: {unavailable, error_responses, rate_limited, cpu_saturation,
memory_saturation, added_latency, network_loss, misconfiguration, none}.
`network_loss` is now injected, and one fault is injected at the gateway (D-175).

Each fault lasts 120 s; scored window and incident time as in v0.1 (D-160, D-120).
15 fault conditions are defined. **The dev and test schedules use 10 of them**
(D-177, G07 back by D-179): G01, G03, G06, G07, G09, G10, G11, G12, G14 and G15.
G02, G04, G05, G08 and G13 stay defined for debug runs, and G04 for the headroom
runs.

| ID | Component | Fault type | Grade | Injection | Depth below gateway | Origin |
|---|---|---|---|---|---|---|
| G01 | mock_llm | error_responses | 5% | mock_llm admin: 503 on 5% of requests | 1 (and worker) | F1 graded |
| G02 | mock_llm | error_responses | 20% | 503 on 20% | 1 | F1 graded |
| G03 | mock_llm | error_responses | 50% | 503 on 50% | 1 | F1 graded |
| G04 | mock_llm | rate_limited | 30% of normal rate | token bucket (as F3) | 1 (and worker) | F3 |
| G05 | retriever | added_latency | +50 ms | Toxiproxy latency toxic on both retriever proxies | 2 | new |
| G06 | retriever | added_latency | +500 ms | same, +500 ms (above the checker's 300 ms timeout) | 2 | new |
| G07 | retriever | cpu_saturation | 1 core | `stress-ng` in the retriever (as F4) | 2 | F4 moved deeper |
| G08 | retriever | unavailable | crash | `docker kill -s KILL retriever` (as F5) | 2 | F5 moved deeper |
| G09 | retriever | misconfiguration | silent | index config points at an empty attack corpus, reload | 2 | F6 moved deeper |
| G10 | redis | unavailable | stop | `docker compose stop redis` (as F2) | 1 and 3, shared | F2 moved deeper |
| G11 | redis | network_loss | 10% packets | `tc netem loss 10%` in the redis container's network namespace | 1 and 3, shared | new |
| G12 | checker | error_responses | 50%, intermittent | checker admin: 500 on 50%, 10 s on / 20 s off, 4 cycles | 1 | new |
| G13 | worker | unavailable | crash | `docker kill -s KILL worker` | async | new |
| G14 | worker | memory_saturation | 95% of limit | worker admin: allocate anonymous memory to 95% of its limit over 30 s, hold | async | new |
| G15 | gateway | misconfiguration | silent | gateway admin: checker timeout set to 20 ms, config reload | 0 (entry) | new (D-175) |

Notes:
- **G09** is the deep version of F6: no errors anywhere; the checker's similarity
  scores drop, so it blocks fewer malicious prompts. The sign is a verdict-share
  shift at the checker with the cause one hop below.
- **G11** uses netem, not Toxiproxy, because Toxiproxy toxics act per
  connection, and pooled Redis connections would make "10%" all or nothing. tc
  runs in a throwaway sidecar container that joins the redis container's network
  namespace (`docker run --rm --network container:<redis> --cap-add NET_ADMIN`,
  app image with iproute2; no sudoers change, D-177). Retransmits show up as
  latency tails and timeouts at three callers. A post-run check, also through a
  sidecar, lists the qdiscs in that namespace and in the host's root namespace,
  logs them per run, and fails the run and stops the batch if a netem qdisc is
  left (D-175, D-177); the reset refuses to start a run with one present.
- **G12** is the intermittent condition. Ground truth records each on-period; the
  incident time is the start of the first.
- **G14** may end in an OOM kill. The run stays valid with its ground truth; the
  OOM event is recorded and reported.
- **G15** is the gateway fault (D-175; details proposed): the checker is healthy,
  but the gateway's own checker timeout is cut to 20 ms, so most checker calls
  time out and the gateway fails closed. The symptoms point at the checker; the
  cause is the entry point. 20 ms confirmed for now (D-177); the debug runs log
  the share of checker calls that time out, and under 50% leads to a proposal
  of 8 to 10 ms before the freeze.
- **Component balance** of the 10 scheduled faults (D-179): retriever 3,
  mock_llm 2, redis 2, checker 1, worker 1, gateway 1. `rate_limited` is no
  longer injected and stays in the label vocabulary.
  The methods are not given the catalog, so the skew is not usable by design, but
  it is stated with the results.

Expected symptoms per condition go into FAULTS.md before the debug runs, as in v0.1.

## Controls and decoys

Control runs have no fault. Ground truth component and type are `none`; the record
carries a `decoy` field. Three control types:

| Type | What happens at the placebo incident time | Why it is a decoy |
|---|---|---|
| plain | nothing | as v0.1 |
| restart | graceful restart of the worker (`docker restart -t 10`; target confirmed in D-175), queue drained first | a container disappears briefly and `up` dips; queue lag rises and recovers within seconds; no request fails. G13 is the same container down for 120 s |
| load spike | loadgen rate x1.5 for 60 s | latency and CPU rise everywhere, no errors; looks like G05 or G07 to a latency or CPU rule |

The spike rate must pass the headroom check (below). A method answering anything
but `none` on a decoy is a false alarm, counted per control type.

## Recording changes

- **Memory from cgroup anon, not `docker stats`.** The v0.1 rule false alarms came
  from `docker stats` memory, which includes reclaimable kernel slab (D-168,
  D-174). The run monitor already reads each container's cgroup v2 files every
  2 s for `cpu.stat` and `memory.events` (`cgroup.csv`). It will also read
  `memory.current`, `memory.max` and from `memory.stat` the fields `anon`, `file`,
  `slab_reclaimable` and `slab_unreclaimable`. The memory feature given to the
  methods becomes `anon / memory.max`. `docker stats` memory stays in the
  recording for comparison and is not given to the methods. RECORDING_FORMAT.md
  and the full view change accordingly.
- **Queue metrics**: the worker exports pending count and oldest pending age
  (from XPENDING), processed and failed message counters.
- **netem state** and **Toxiproxy toxics** are read back by the injector to verify
  injection; neither is in any view.
- **Resumable, blocked schedule.** The v0.1 test set stopped at 92 of 140 runs and
  could not resume, so classes were unequal (D-172). The v0.2 schedule is built in
  blocks of 12 runs (each scheduled condition once, D-177; seeded order
  inside the block), and the runner can resume at a schedule index with the same
  seed. A stop at a deadline then leaves complete, balanced blocks.
- **Toxiproxy stale-DNS stall**: handled as in v0.1 (D-162, D-164); revisited only
  if the debug runs show reset failures (D-175).

## Capacity plan

### Read the host state first (read only)

Before any v0.2 container runs: `free -m`, `nproc`, `/proc/pressure/{cpu,memory,io}`,
`vmstat 1` for 10 minutes, `docker stats --no-stream`, and for the Coach backend
units `systemctl show -p ActiveState,MemoryCurrent,MemoryPeak,CPUUsageNSec` and
`systemctl list-timers`. Nothing on the Coach side, Caddy, ufw or SSH is changed
(D-157). The Coach backend keeps running as normal during every measurement; it
is idle unless the owner uses it, and its backup timer runs at 03:30
Europe/Berlin.

### Headroom rule (D-121 adapted)

- Candidates in order: 30, 20, 15 rps. Expected: **20 rps** (estimate: about twice
  the spans per request of v0.1, which passed at 30 rps).
- At each candidate, one debug run each of the heaviest conditions: G10 (redis
  down: retriever falls back to CPU), G07 (retriever CPU), G04 (mock_llm 429:
  retries in two callers) and the load-spike decoy (x1.5). G04 is a
  headroom-only condition (D-177, D-179).
- Implemented in `blastradius.v02.capacity` (offline, tested; not run yet):
  `survey` reads the host state, the run monitors sample `MemAvailable` every 2 s,
  each run records the Coach units before and after (`systemctl show`, read only),
  and `evaluate` applies the rules below and picks the rate or stops.
- A candidate passes if, in every one of those runs:
  1. no container is OOM-killed or restarted except by the injection;
  2. every container except the one under a CPU injection is throttled for at
     most 10% of the fault window (cgroup `cpu.stat` `throttled_usec`);
  3. loadgen schedule lag p99 at most 50 ms;
  4. trace completeness at least 0.99;
  5. host `MemAvailable` stays at or above 1 GiB for the whole run (new: leaves
     room for the Coach backend);
  6. the Coach units stay active, and their memory and CPU before and after the
     run are recorded.
- The highest passing candidate becomes the load rate.
- **Stop rule**: if 15 rps fails, or rule 5 fails at any candidate, stop and report
  the numbers to the owner with options (lower Jaeger load, drop a container,
  change limits). Nothing is shrunk without an owner decision.

## Run counts and recording time

Per-run time: v0.1 test runs were spaced 461 s apart (TEST_COMPLETE.md, now in
docs/archive/REPORTS.md). v0.2 has
more containers to reset and more data to export; planning figure 480 s, so
7.5 runs per hour.

| Set | Composition | Runs | Hours (estimate) |
|---|---|---|---|
| Headroom | 4 runs per candidate, up to 3 candidates | 4 to 12 | 0.5 to 1.6 |
| Debug | 1 per scheduled condition | 13 | 1.7 |
| Dev | 2 per fault, 3 per control type | 29 | 3.9 |
| Test | 8 per fault, 10 per control type | 110 | 14.7 |

- Recording window per night: 18:15 to 05:45 UTC (11.5 h), pausing for 25 minutes
  around the Coach backup (03:30 Europe/Berlin; D-175: no run starts if it would
  overlap the pause): about 11 h, **about 83 runs per night**.
- Counts by D-179 (amends D-177): 8 blocks of the 13 conditions plus 6 extra
  control runs dealt over the first 6 blocks (`--plan test`); dev 2 blocks plus 3
  extra controls (`--plan dev`). Dev fits in one night; test needs 2 nights. The
  runner resumes inside a block, and only complete blocks are balanced.
- Test: 80 fault runs and 30 controls. Per fault n = 8 (8 of 8 gives 0.68 to
  1.00), per control type n = 10. Power of the two preregistered comparisons
  (D-179): a top-1 difference of 0.15 has power 0.93 at the strict Holm bound,
  0.10 has 0.55; the false-alarm comparison has 0.88 for a v0.1-sized gap
  (rules 0.35 vs 0.00).
- Dev caveat: 2 runs per fault gives the tuning procedures 20 fault runs and 9
  controls.

## LLM budget (project cap EUR 10, D-175)

Spent so far: EUR 1.8737 over 662 calls (`llm_spend/ledger.jsonl` on main). With
a EUR 10 cap, EUR 8.13 remain.

Prices: `llm_spend/prices.yaml` (read 2026-11-25; they match Anthropic's current
model table): Haiku 5.5 USD 0.10 / 0.50 per million input / output tokens, Opus
5.5 USD 4 / 20, batch half. The guard converts at 1.0 and adds 10%.

**Prompt size (estimate).** The v0.1 V2 prompt averaged 5,001 input tokens on the
full view at 120 s (results.json) for 4 components. v0.2 has 6 components, deeper
span trees and queue metrics: expected 8,000 to 10,000 input tokens. Planned at
10,000 input and 300 output tokens per call (v0.1 output means were 78 to 265).
The pre-freeze measurement replaces these with measured means.

Cost per call at 10,000 / 300: Haiku EUR 0.00127 (standard); Opus EUR 0.0506
(standard) or EUR 0.0253 (batch).

| Item | API | Calls | EUR |
|---|---|---|---|
| Dev prompt tuning, Haiku, up to 3 variants x 29 dev runs | standard | 87 | 0.11 |
| Pre-freeze measurement, 5 dev calls per model | standard | 10 | 0.26 |
| Test, Haiku, 110 runs x 2 views, 120 s | standard | 220 | 0.28 |
| Test, Haiku extras on the subset: samples 2 and 3, cuts 15/30/60 s, full view | standard | 325 | 0.41 |
| Test, Opus, all 110 runs, full view, 120 s (D-175) | batch | 110 | 2.78 |
| Reserve | | | 1.00 |
| **Total new spend** | | | **4.84** |
| **Project total** with EUR 1.87 spent | | | **6.71** |

- Subset for the Haiku extras: seeded and stratified, 5 runs per condition (65
  runs), drawn from run ids before scoring, as D-173.
- Opus runs on every test run through the Message Batches API (D-175), so it has
  every test fault run and joins both preregistered families. Batch items that
  come back errored, expired or canceled stay counted as spent; whether they are
  billed is unverified (D-177).
- Sensitivity: EUR 8.38 project total at 15,000 input tokens per call, EUR 10.05
  at 20,000 (over the cap). If the pre-freeze measurement breaks the cap, work
  stops for an owner decision (as D-064).

## Preregistration plan

Order of work. Each step's entries go into DECISIONS.md before the next step
starts; anything changed after a later step is logged as made after results.

1. **Before any v0.2 container runs**: topology, timeouts, retries and fallbacks;
   label vocabulary; recording changes (cgroup anon); headroom rule and stop rule.
2. **Before the debug runs**: the fault catalog (conditions, grades, injection,
   verification, revert) and the decoys, with expected symptoms in FAULTS.md.
   Debug runs check that each injection works and is verified; symptoms are
   compared with the expectations, and differences are written as "revised after
   debug runs". No RCA method runs on debug data. The visibility check
   (`blastradius.v02.visibility`, D-178) confirms that each fault moves at least
   one raw signal the methods receive (errors, latency, block rate, CPU, anon
   memory, queue depth); a fault with none is reported, and the evidence is
   fixed, not the fault.
3. **Before dev recording**: catalog frozen; run counts (D-179); seed ranges (proposed:
   dev 30000 to 34999, test 35000 to 39999); the blocked schedule.
4. **Before any method runs on v0.2 data**: primary metric and scoring, written as
   one entry:
   - primary family 1: top-1 component accuracy, full view, cut 120 s, sample 1,
     all test fault runs pooled; each method against the rule baseline
     (statistical, Haiku 5.5, Opus 5.5); exact McNemar; paired bootstrap CI;
   - primary family 2 (D-175): false alarm rate on the 30 test controls, same
     methods against the rule baseline, exact McNemar on paired control outcomes;
   - Holm over both families together, alpha 0.05;
   - scoring rules for the new cases: G11 is scored as (redis, network_loss);
     G12's scored window is the whole 120 s; a decoy counts as a control;
   - descriptive: per condition, per grade, per control type, app-only view,
     evidence cuts, time to diagnosis, cost.
5. **Dev**: method changes are limited to the topology description, the new
   features (anon memory, queue metrics) and the D-167 and D-169 tuning
   procedures, re-run on v0.2 dev data. The methods are already v0.2-aware
   (D-179): a view carries its topology, the rules read block share and queue
   depth on their own, the statistical method scores the queue gauges, and the
   LLM prompt, schema and summary use the v0.2 components. v0.1 outputs are
   unchanged (golden test). The thresholds of the new rules are untuned
   defaults for the dev procedure. If the visibility check finds G09 not
   visible, a higher malicious share of the load mix for all runs is proposed
   before dev; the fault is not changed (D-179).
6. **Freeze** (D-042): tag `v0.2-freeze`, values logged; then the test set.

## Open questions

The questions of the earlier versions are answered in D-175 and D-177. None open.
