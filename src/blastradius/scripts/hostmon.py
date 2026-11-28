"""Host-side monitors for stage 1 measurements (calibration, capacity, baseline).

Runs on the server host, not in a container:
  uv run python -m blastradius.scripts.hostmon record --out DIR     # until SIGTERM
  uv run python -m blastradius.scripts.hostmon summary DIR [--start T --end T]
  uv run python -m blastradius.scripts.hostmon states

Files written by `record`:
  vmstat.txt         `vmstat -n 1`, each line prefixed with a unix timestamp
  docker_stats.csv   one row per container per sample, about every 2 s
  memory_peak.json   cgroup v2 memory.peak per container at stop (since container start)
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import signal
import statistics
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

DOCKER_STATS_INTERVAL_S = 2.0
PROJECT_PREFIX = "blastradius-"
CGROUP_ROOT = Path("/sys/fs/cgroup/system.slice")

_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
}


def parse_size(text: str) -> int:
    """'23.41MiB' -> bytes. Accepts the units docker stats prints."""
    m = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]+)\s*", text)
    if not m:
        raise ValueError(f"not a size: {text!r}")
    unit = m.group(2).lower()
    if unit not in _UNITS:
        raise ValueError(f"unknown unit: {text!r}")
    return round(float(m.group(1)) * _UNITS[unit])


@dataclass
class StatsRow:
    ts: float
    name: str
    cpu_pct: float
    mem_bytes: int
    mem_limit_bytes: int


def parse_docker_stats_line(ts: float, line: str) -> StatsRow:
    """One `docker stats --format '{{json .}}'` line."""
    d = json.loads(line)
    used, limit = (part.strip() for part in d["MemUsage"].split("/"))
    return StatsRow(
        ts=ts,
        name=d["Name"],
        cpu_pct=float(d["CPUPerc"].rstrip("%") or 0.0),
        mem_bytes=parse_size(used),
        mem_limit_bytes=parse_size(limit),
    )


def service_name(container: str) -> str:
    """'blastradius-mock_llm-1' -> 'mock_llm'."""
    name = container.removeprefix(PROJECT_PREFIX)
    return re.sub(r"-\d+$", "", name)


def read_stats_csv(path: Path) -> list[StatsRow]:
    with path.open() as f:
        return [
            StatsRow(
                ts=float(r["ts"]),
                name=r["name"],
                cpu_pct=float(r["cpu_pct"]),
                mem_bytes=int(r["mem_bytes"]),
                mem_limit_bytes=int(r["mem_limit_bytes"]),
            )
            for r in csv.DictReader(f)
        ]


def memory_summary(
    rows: list[StatsRow], start: float | None = None, end: float | None = None
) -> dict:
    """Per service mean and peak memory (docker stats samples) against the limit,
    plus the peak of the per-sample total over all containers."""
    rows = [r for r in rows if (start is None or r.ts >= start) and (end is None or r.ts < end)]
    by: dict[str, list[StatsRow]] = {}
    for r in rows:
        by.setdefault(service_name(r.name), []).append(r)
    per = {}
    for svc, rs in sorted(by.items()):
        peak = max(r.mem_bytes for r in rs)
        limit = rs[-1].mem_limit_bytes
        per[svc] = {
            "samples": len(rs),
            "mean_mib": statistics.fmean(r.mem_bytes for r in rs) / 2**20,
            "peak_mib": peak / 2**20,
            "limit_mib": limit / 2**20,
            "peak_of_limit": peak / limit if limit else None,
            "cpu_pct_mean": statistics.fmean(r.cpu_pct for r in rs),
            "cpu_pct_max": max(r.cpu_pct for r in rs),
        }
    totals: dict[float, int] = {}
    for r in rows:
        totals[r.ts] = totals.get(r.ts, 0) + r.mem_bytes
    return {
        "per_service": per,
        "total_peak_mib": max(totals.values()) / 2**20 if totals else None,
    }


@dataclass
class VmstatRow:
    ts: float
    us: float
    sy: float
    id: float
    wa: float
    st: float


def parse_vmstat_timed(lines: list[str]) -> list[VmstatRow]:
    """Lines written by `record`: '<unix ts> <vmstat line>'. Columns are found by
    name from the header, so the extra 'gu' column of procps 4 is fine."""
    out: list[VmstatRow] = []
    cols: list[str] | None = None
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        ts_text, fields = parts[0], parts[1:]
        if "st" in fields and "us" in fields:
            cols = fields
            continue
        if cols is None or len(fields) != len(cols) or not all(p.isdigit() for p in fields):
            continue
        row = dict(zip(cols, fields, strict=True))
        out.append(
            VmstatRow(
                ts=float(ts_text),
                us=float(row["us"]),
                sy=float(row["sy"]),
                id=float(row["id"]),
                wa=float(row["wa"]),
                st=float(row["st"]),
            )
        )
    # The first vmstat line is the average since boot, not a 1 s sample.
    return out[1:]


def steal_summary(
    rows: list[VmstatRow], start: float | None = None, end: float | None = None
) -> dict:
    rows = [r for r in rows if (start is None or r.ts >= start) and (end is None or r.ts < end)]
    if not rows:
        return {"samples": 0, "steal_mean": None, "steal_max": None, "idle_mean": None}
    return {
        "samples": len(rows),
        "steal_mean": statistics.fmean(r.st for r in rows),
        "steal_max": max(r.st for r in rows),
        "idle_mean": statistics.fmean(r.id for r in rows),
        "user_sys_mean": statistics.fmean(r.us + r.sy for r in rows),
    }


@dataclass
class ContainerState:
    name: str
    id: str
    status: str
    health: str
    started_at: str
    restart_count: int
    oom_killed: bool
    exit_code: int


def container_states() -> list[ContainerState]:
    ids = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=blastradius"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    if not ids:
        return []
    raw = subprocess.run(
        ["docker", "inspect", *ids], check=True, capture_output=True, text=True
    ).stdout
    out = []
    for c in json.loads(raw):
        st = c["State"]
        out.append(
            ContainerState(
                name=c["Name"].lstrip("/"),
                id=c["Id"],
                status=st["Status"],
                health=(st.get("Health") or {}).get("Status", "none"),
                started_at=st["StartedAt"],
                restart_count=int(c.get("RestartCount", 0)),
                oom_killed=bool(st.get("OOMKilled")),
                exit_code=int(st.get("ExitCode", 0)),
            )
        )
    return sorted(out, key=lambda s: s.name)


def state_problems(before: list[ContainerState], after: list[ContainerState]) -> list[str]:
    """Restarts, OOM kills or stopped containers between two snapshots."""
    problems = []
    prev = {s.name: s for s in before}
    for s in after:
        p = prev.get(s.name)
        if s.status != "running":
            problems.append(f"{s.name}: {s.status} (exit {s.exit_code})")
        if s.oom_killed:
            problems.append(f"{s.name}: OOM killed")
        if p is not None and (s.started_at != p.started_at or s.restart_count != p.restart_count):
            problems.append(f"{s.name}: restarted (started {p.started_at} -> {s.started_at})")
    for name in prev.keys() - {s.name for s in after}:
        problems.append(f"{name}: missing")
    return problems


def memory_peaks(states: list[ContainerState], root: Path = CGROUP_ROOT) -> dict:
    """cgroup v2 memory.peak per service, since the container started. Includes
    page cache, so it is at or above the docker stats figure."""
    out = {}
    for s in states:
        scope = root / f"docker-{s.id}.scope"
        try:
            peak = int((scope / "memory.peak").read_text())
            limit_text = (scope / "memory.max").read_text().strip()
        except OSError:
            continue
        limit = None if limit_text == "max" else int(limit_text)
        out[service_name(s.name)] = {
            "peak_mib": peak / 2**20,
            "limit_mib": None if limit is None else limit / 2**20,
            "peak_of_limit": None if not limit else peak / limit,
            "since": s.started_at,
        }
    return out


class Recorder:
    """vmstat and docker stats in background threads, written to `out`."""

    def __init__(self, out: Path, interval_s: float = DOCKER_STATS_INTERVAL_S) -> None:
        self.out = out
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._vmstat: subprocess.Popen | None = None

    def start(self) -> Recorder:
        self.out.mkdir(parents=True, exist_ok=True)
        self._vmstat = subprocess.Popen(
            ["vmstat", "-n", "1"], stdout=subprocess.PIPE, text=True, bufsize=1
        )
        self._threads = [
            threading.Thread(target=self._vmstat_loop, daemon=True),
            threading.Thread(target=self._stats_loop, daemon=True),
        ]
        for t in self._threads:
            t.start()
        return self

    def _vmstat_loop(self) -> None:
        assert self._vmstat is not None and self._vmstat.stdout is not None
        with (self.out / "vmstat.txt").open("w") as f:
            for line in self._vmstat.stdout:
                f.write(f"{time.time():.3f} {line}")
                f.flush()

    def _stats_loop(self) -> None:
        fields = [f for f in StatsRow.__dataclass_fields__]
        with (self.out / "docker_stats.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            while not self._stop.is_set():
                tick = time.time()
                proc = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
                    capture_output=True,
                    text=True,
                )
                ts = time.time()
                for line in proc.stdout.splitlines():
                    if PROJECT_PREFIX in line:
                        writer.writerow(asdict(parse_docker_stats_line(ts, line)))
                f.flush()
                self._stop.wait(max(0.0, self.interval_s - (time.time() - tick)))

    def stop(self) -> None:
        self._stop.set()
        if self._vmstat is not None:
            self._vmstat.terminate()
            self._vmstat.wait(timeout=5)
        for t in self._threads:
            t.join(timeout=10)
        try:
            peaks = memory_peaks(container_states())
        except (OSError, subprocess.CalledProcessError) as exc:
            peaks = {"error": str(exc)}
        (self.out / "memory_peak.json").write_text(json.dumps(peaks, indent=2) + "\n")


def summarise_dir(out: Path, start: float | None = None, end: float | None = None) -> dict:
    vm = parse_vmstat_timed((out / "vmstat.txt").read_text().splitlines())
    stats = read_stats_csv(out / "docker_stats.csv")
    peaks_path = out / "memory_peak.json"
    return {
        "steal": steal_summary(vm, start, end),
        "memory_docker_stats": memory_summary(stats, start, end),
        "memory_cgroup_peak": json.loads(peaks_path.read_text()) if peaks_path.exists() else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="blastradius.scripts.hostmon")
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--out", type=Path, required=True)
    rec.add_argument("--duration", type=float, default=None, help="seconds; default until SIGTERM")
    summ = sub.add_parser("summary")
    summ.add_argument("dir", type=Path)
    summ.add_argument("--start", type=float, default=None)
    summ.add_argument("--end", type=float, default=None)
    sub.add_parser("states")
    args = parser.parse_args()

    if args.cmd == "states":
        print(json.dumps([asdict(s) for s in container_states()], indent=2))
        return
    if args.cmd == "summary":
        print(json.dumps(summarise_dir(args.dir, args.start, args.end), indent=2))
        return

    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    before = container_states()
    (args.out).mkdir(parents=True, exist_ok=True)
    rec_ = Recorder(args.out).start()
    done.wait(args.duration)
    rec_.stop()
    after = container_states()
    (args.out / "container_states.json").write_text(
        json.dumps(
            {
                "before": [asdict(s) for s in before],
                "after": [asdict(s) for s in after],
                "problems": state_problems(before, after),
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
