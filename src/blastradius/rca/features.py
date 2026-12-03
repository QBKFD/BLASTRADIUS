"""Per-component evidence over a time window, shared by the rule baseline and the
statistical method (D-136).

`Evidence(view)` indexes a view once. `features(component, t0, t1)` returns a dict
of feature name -> value for events that ended in [t0, t1). A feature is left out
when it cannot be computed (too few events, no data source in this view).

Feature names:
  traces   served_rate, calls_rate, served_ratio, conn_err_share, timeout_share,
           err5xx_share, throttle_share, latency_p50, excl_p50, attr:<key>=<value>
  metrics  m_present, m_up, m_rate, m_err5xx_share, m_throttle_share,
           m_latency_mean, m_attr:<label>=<value>
  docker   d_present, d_cpu, d_mem_frac
"""

from __future__ import annotations

import bisect
import statistics
from collections import defaultdict
from dataclasses import dataclass

from blastradius.rca.recording import RUNNING, Series, Span, View

REQUESTS_TOTAL = "http_server_requests_total"
DURATION = "http_server_request_duration_seconds"
LABELS_NOT_CATEGORIES = frozenset({"job", "instance", "service", "route", "le"})
DEFAULT_SCRAPE_S = 5.0
# Gauges read as features (mean over the window): the v0.2 queue depth metrics
# (D-178). Other gauges (in-flight requests, process_*) stay out, so v0.1
# recordings give the same features as before.
GAUGE_PREFIXES = ("worker_queue_",)


def memory_fraction(d) -> float | None:
    """Memory over its limit for one docker row. Uses cgroup anon when the
    recording has it (v0.2, D-175); docker stats memory otherwise (v0.1, where it
    includes reclaimable slab, D-168, D-174)."""
    if not d.mem_limit_bytes:
        return None
    used = d.mem_anon_bytes if getattr(d, "mem_anon_bytes", None) is not None else d.mem_bytes
    return None if used is None else used / d.mem_limit_bytes


@dataclass(frozen=True)
class FeatureParams:
    # A share, rate ratio or percentile needs at least this many events (D-137).
    min_events: int = 5
    # A span attribute is categorical if it is a string or bool with at most this
    # many distinct values in the view.
    max_categories: int = 10


def http_status(attrs: dict) -> int | None:
    raw = attrs.get("http.response.status_code", attrs.get("http.status_code"))
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def call_outcome(span: Span) -> str:
    """ok, throttled, http_5xx, http_4xx, timeout or conn_error (D-138)."""
    status = http_status(span.attributes)
    if status is not None:
        if status == 429:
            return "throttled"
        if status >= 500:
            return "http_5xx"
        if status >= 400:
            return "http_4xx"
        return "ok"
    if span.status == "error":
        text = " ".join([*span.exception_types(), span.status_message]).lower()
        return "timeout" if "timeout" in text else "conn_error"
    return "ok"


def request_outcome(status: str) -> str | None:
    """Outcome of a loadgen request, the caller of the gateway. Overflow (never
    sent) is skipped."""
    if status.isdigit():
        code = int(status)
        if code == 429:
            return "throttled"
        if code >= 500:
            return "http_5xx"
        return "http_4xx" if code >= 400 else "ok"
    if status == "timeout":
        return "timeout"
    if status == "overflow":
        return None
    return "conn_error"


class _Steps:
    """Increments at sample times, with prefix sums for window totals."""

    def __init__(self, points: list[tuple[float, float]]) -> None:
        points.sort()
        self.ts = [p[0] for p in points]
        self.cum = [0.0]
        for _, v in points:
            self.cum.append(self.cum[-1] + v)

    def total(self, t0: float, t1: float) -> float:
        i, j = bisect.bisect_left(self.ts, t0), bisect.bisect_left(self.ts, t1)
        return self.cum[j] - self.cum[i]


def _increments(s: Series, born_after: float) -> list[tuple[float, float]]:
    """Counter increments between samples; a drop is a reset (the new value is the
    increment). A series first seen after `born_after` started from zero."""
    out = []
    prev = None
    for ts, v in s.samples:
        if prev is None:
            if ts > born_after:
                out.append((ts, v))
        else:
            out.append((ts, v - prev if v >= prev else v))
        prev = v
    return out


class _Sorted:
    """Events sorted by end time."""

    def __init__(self, events: list[tuple]) -> None:
        events.sort(key=lambda e: e[0])
        self.ts = [e[0] for e in events]
        self.events = events

    def window(self, t0: float, t1: float) -> list[tuple]:
        return self.events[bisect.bisect_left(self.ts, t0) : bisect.bisect_left(self.ts, t1)]


def _share(events: list, pred, min_events: int) -> float | None:
    if len(events) < min_events:
        return None
    return sum(1 for e in events if pred(e)) / len(events)


class Evidence:
    def __init__(self, view: View, params: FeatureParams | None = None) -> None:
        self.view = view
        self.topology = view.topology
        self.params = params or FeatureParams()
        self._index_spans(view.spans)
        self._index_requests()
        self._index_series(view.series)
        self._index_docker()

    # indexing

    def _index_spans(self, spans: tuple[Span, ...]) -> None:
        served: dict[str, list] = defaultdict(list)
        calls: dict[str, list] = defaultdict(list)
        client_by_trace: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
        for sp in spans:
            if sp.kind == "server" and sp.service in self.topology.components:
                served[sp.service].append(
                    (sp.end, http_status(sp.attributes), sp.duration, sp.attributes, sp)
                )
            elif sp.kind == "client":
                target = self.topology.client_target(sp.attributes)
                if target is not None:
                    calls[target].append((sp.end, call_outcome(sp), sp.duration))
                client_by_trace[(sp.trace_id, sp.service)].append((sp.start, sp.end))
        excl: dict[str, list] = defaultdict(list)
        for c, events in served.items():
            for end, _, dur, _, sp in events:
                waits = client_by_trace.get((sp.trace_id, sp.service), [])
                excl[c].append((end, dur - _union_within(waits, sp.start, sp.end)))
        self.served = {c: _Sorted(served.get(c, [])) for c in self.topology.components}
        self.calls = {c: _Sorted(calls.get(c, [])) for c in self.topology.components}
        self.excl = {c: _Sorted(excl.get(c, [])) for c in self.topology.components}
        values: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
        for c, events in served.items():
            for *_, attrs, _ in events:
                for k, v in attrs.items():
                    if isinstance(v, str | bool):
                        values[c][k].add(v)
        # Categorical attribute -> every value seen in the view (absent in a window = 0).
        self.categorical = {
            c: {
                k: sorted(vs, key=str)
                for k, vs in sorted(values[c].items())
                if len(vs) <= self.params.max_categories
            }
            for c in self.topology.components
        }
        self.has_server_spans = {c: bool(served.get(c)) for c in self.topology.components}

    def _index_requests(self) -> None:
        events = []
        for r in self.view.requests:
            outcome = request_outcome(r.status)
            if outcome is not None:
                dur = (r.latency_ms or 0.0) / 1000.0
                events.append((r.visible_ts, outcome, dur))
        if events:
            entry = self.topology.entry
            self.calls[entry] = _Sorted(events + self.calls[entry].events)

    def _index_series(self, series: tuple[Series, ...]) -> None:
        by_job: dict[str, list[Series]] = defaultdict(list)
        for s in series:
            if s.labels.get("job") is not None:
                by_job[s.labels["job"]].append(s)
        self.scrape_s = _infer_scrape(series)
        self.job_sample_ts: dict[str, list[float]] = {}
        self.up: dict[str, _Sorted] = {}
        self.req_steps: dict[str, dict[str, _Steps]] = {}
        self.dur_steps: dict[str, tuple[_Steps, _Steps]] = {}
        self.cat_steps: dict[str, dict[str, dict[str, _Steps]]] = {}
        self.gauges: dict[str, dict[str, _Sorted]] = {}
        for job, items in by_job.items():
            self.gauges[job] = {
                s.name: _Sorted([(ts, v) for ts, v in s.samples])
                for s in items
                if s.name.startswith(GAUGE_PREFIXES)
            }
            app = [s for s in items if s.name != "up" and not s.name.startswith("scrape_")]
            first = min((s.samples[0][0] for s in app if s.samples), default=0.0)
            born_after = first + 1.5 * self.scrape_s
            self.job_sample_ts[job] = sorted({ts for s in app for ts, _ in s.samples})
            ups = [p for s in items if s.name == "up" for p in s.samples]
            if ups:
                self.up[job] = _Sorted([(ts, v) for ts, v in ups])
            status_points: dict[str, list] = defaultdict(list)
            sum_points: list = []
            count_points: list = []
            cat_points: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
            for s in app:
                if s.name == REQUESTS_TOTAL:
                    status_points[s.labels.get("status", "")] += _increments(s, born_after)
                elif s.name == DURATION + "_sum":
                    sum_points += _increments(s, born_after)
                elif s.name == DURATION + "_count":
                    count_points += _increments(s, born_after)
                elif s.name.endswith("_total"):
                    extra = [k for k in s.labels if k not in LABELS_NOT_CATEGORIES]
                    if len(extra) == 1:
                        label = extra[0]
                        cat_points[label][s.labels[label]] += _increments(s, born_after)
            self.req_steps[job] = {k: _Steps(v) for k, v in status_points.items()}
            self.dur_steps[job] = (_Steps(sum_points), _Steps(count_points))
            self.cat_steps[job] = {
                label: {v: _Steps(p) for v, p in vals.items()} for label, vals in cat_points.items()
            }

    def _index_docker(self) -> None:
        self.docker_ts: list[float] = []
        self.docker: dict[str, _Sorted] = {}
        if self.view.docker is None:
            return
        rows: dict[str, list] = defaultdict(list)
        for d in self.view.docker:
            c = self.topology.container_component(d.container)
            if c is not None:
                running = d.state == RUNNING
                frac = memory_fraction(d) if running else None
                rows[c].append((d.ts, d.cpu_pct if running else None, frac, running))
        self.docker_ts = sorted({d.ts for d in self.view.docker})
        self.docker = {c: _Sorted(v) for c, v in rows.items()}

    # features

    def features(self, c: str, t0: float, t1: float) -> dict[str, float]:
        if c not in self.topology.components:
            raise ValueError(c)
        out: dict[str, float | None] = {}
        self._trace_features(c, t0, t1, out)
        if c in self.topology.jobs:
            self._metric_features(self.topology.jobs[c], t0, t1, out)
        if self.view.docker is not None:
            self._docker_features(c, t0, t1, out)
        return {k: v for k, v in out.items() if v is not None}

    def _trace_features(self, c: str, t0: float, t1: float, out: dict) -> None:
        n = self.params.min_events
        dt = t1 - t0
        served = self.served[c].window(t0, t1)
        calls = self.calls[c].window(t0, t1)
        out["served_rate"] = len(served) / dt
        out["calls_rate"] = len(calls) / dt
        if self.has_server_spans[c] and len(calls) >= n:
            out["served_ratio"] = min(1.0, len(served) / len(calls))
        out["conn_err_share"] = _share(calls, lambda e: e[1] == "conn_error", n)
        out["timeout_share"] = _share(calls, lambda e: e[1] == "timeout", n)
        if len(served) >= n:
            out["err5xx_share"] = _share(served, lambda e: (e[1] or 0) >= 500, n)
            out["throttle_share"] = _share(served, lambda e: e[1] == 429, n)
            out["latency_p50"] = statistics.median(e[2] for e in served)
            excl = self.excl[c].window(t0, t1)
            out["excl_p50"] = statistics.median(e[1] for e in excl)
            for key, known in self.categorical[c].items():
                counts: dict = defaultdict(int)
                for e in served:
                    if key in e[3]:
                        counts[e[3][key]] += 1
                for value in known:
                    out[f"attr:{key}={value}"] = counts[value] / len(served)
        else:
            out["err5xx_share"] = _share(calls, lambda e: e[1] == "http_5xx", n)
            out["throttle_share"] = _share(calls, lambda e: e[1] == "throttled", n)
            ok = [e[2] for e in calls if e[1] == "ok"]
            if len(ok) >= n:
                out["latency_p50"] = statistics.median(ok)

    def _metric_features(self, job: str, t0: float, t1: float, out: dict) -> None:
        n = self.params.min_events
        expected = max(1, round((t1 - t0) / self.scrape_s))
        ts = self.job_sample_ts.get(job, [])
        seen = bisect.bisect_left(ts, t1) - bisect.bisect_left(ts, t0)
        if ts or job in self.up:
            out["m_present"] = min(1.0, seen / expected)
        if job in self.up:
            ups = self.up[job].window(t0, t1)
            if ups:
                out["m_up"] = statistics.fmean(e[1] for e in ups)
        steps = self.req_steps.get(job, {})
        by_status = {k: s.total(t0, t1) for k, s in steps.items()}
        total = sum(by_status.values())
        if steps:
            out["m_rate"] = total / (t1 - t0)
        if total >= n:
            out["m_err5xx_share"] = (
                sum(v for k, v in by_status.items() if k.isdigit() and int(k) >= 500) / total
            )
            out["m_throttle_share"] = by_status.get("429", 0.0) / total
        if job in self.dur_steps:
            s_sum, s_count = self.dur_steps[job]
            cnt = s_count.total(t0, t1)
            if cnt >= n:
                out["m_latency_mean"] = s_sum.total(t0, t1) / cnt
        for name, points in self.gauges.get(job, {}).items():
            vals = points.window(t0, t1)
            if vals:
                out[f"m_gauge:{name}"] = statistics.fmean(e[1] for e in vals)
        for label, values in self.cat_steps.get(job, {}).items():
            totals = {v: s.total(t0, t1) for v, s in values.items()}
            all_ = sum(totals.values())
            if all_ >= n:
                for v, k in totals.items():
                    out[f"m_attr:{label}={v}"] = k / all_

    def _docker_features(self, c: str, t0: float, t1: float, out: dict) -> None:
        sample_ts = self.docker_ts
        n_samples = bisect.bisect_left(sample_ts, t1) - bisect.bisect_left(sample_ts, t0)
        if n_samples == 0:
            return
        rows = self.docker[c].window(t0, t1) if c in self.docker else []
        # Present = sampled and running; a stopped container has an exited row.
        out["d_present"] = sum(1 for r in rows if r[3]) / n_samples
        cpus = [r[1] for r in rows if r[1] is not None]
        if cpus:
            out["d_cpu"] = statistics.fmean(cpus)
            fracs = [r[2] for r in rows if r[2] is not None]
            if fracs:
                out["d_mem_frac"] = max(fracs)


def _union_within(intervals: list[tuple[float, float]], lo: float, hi: float) -> float:
    total = 0.0
    cur_s = cur_e = None
    for s, e in sorted(intervals):
        s, e = max(s, lo), min(e, hi)
        if e <= s:
            continue
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def _infer_scrape(series: tuple[Series, ...]) -> float:
    """Median gap between samples of `up` (or of any series), default 5 s."""
    pick = [s for s in series if s.name == "up"] or list(series)
    gaps = [b[0] - a[0] for s in pick[:20] for a, b in zip(s.samples, s.samples[1:], strict=False)]
    gaps = [g for g in gaps if g > 0]
    return statistics.median(gaps) if gaps else DEFAULT_SCRAPE_S


def baseline_window(incident: float, baseline_s: float, gap_s: float, start: float):
    """[incident - gap - baseline, incident - gap), clipped at `start` (the view's
    analysis start: data start, or the settle end when the manifest gives it)."""
    return max(start, incident - gap_s - baseline_s), incident - gap_s
