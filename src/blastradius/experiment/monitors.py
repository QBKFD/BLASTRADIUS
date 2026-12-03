"""Host monitors for one experiment run: vmstat 1 s and docker stats about 2 s.

Reuses hostmon.Recorder for vmstat (unchanged, D-102) and replaces its docker
stats loop: `docker stats --no-stream` lists only running containers, but a run
must show a stopped container as a row with its state (RECORDING_FORMAT.md). Each
sample therefore also runs `docker ps -a` for the compose project.

Writes into `out`: vmstat.txt (as hostmon), docker_stats.csv (final format),
memory_peak.json (as hostmon) and cgroup.csv: per running container and sample,
cgroup v2 `cpu.stat` (nr_periods, nr_throttled, throttled_usec) and
`memory.events` oom_kill, for the load headroom rule (D-121), and since v0.2
`memory.current`, `memory.max` and the `memory.stat` fields anon, file,
slab_reclaimable and slab_unreclaimable (D-175). cgroup.csv stays in the raw
folder and is not part of a recording; each container's anon bytes also go into
docker_stats.csv (`mem_anon_bytes`), which is.
"""

from __future__ import annotations

import csv
import subprocess
import time
from pathlib import Path

from blastradius.experiment import recorder
from blastradius.scripts import hostmon

PS_ARGV = [
    "docker",
    "ps",
    "-a",
    "--filter",
    "label=com.docker.compose.project=blastradius",
    "--no-trunc",
    "--format",
    "{{.Names}}\t{{.State}}\t{{.ID}}",
]
MEMORY_STAT_FIELDS = ("anon", "file", "slab_reclaimable", "slab_unreclaimable")
CGROUP_COLUMNS = [
    "ts", "container", "nr_periods", "nr_throttled", "throttled_usec", "oom_kill",
    "memory_current", "memory_max", *MEMORY_STAT_FIELDS,
]  # fmt: skip
STATS_ARGV = ["docker", "stats", "--no-stream", "--format", "{{json .}}"]


def parse_stats(lines: list[str]) -> dict[str, tuple[float, int, int]]:
    out = {}
    for line in lines:
        if hostmon.PROJECT_PREFIX not in line:
            continue
        row = hostmon.parse_docker_stats_line(0.0, line)
        out[row.name] = (row.cpu_pct, row.mem_bytes, row.mem_limit_bytes)
    return out


def parse_ps(lines: list[str]) -> tuple[list[str], dict[str, str]]:
    """'name<TAB>state<TAB>id' lines -> ('name<TAB>state' lines, running name -> id)."""
    ps_lines, ids = [], {}
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ps_lines.append(f"{parts[0]}\t{parts[1]}")
        if parts[1].strip() == "running":
            ids[parts[0]] = parts[2].strip()
    return ps_lines, ids


def parse_kv(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("-").isdigit():
            out[parts[0]] = int(parts[1])
    return out


def read_cgroup(container_id: str, root: Path = hostmon.CGROUP_ROOT) -> dict | None:
    scope = root / f"docker-{container_id}.scope"
    try:
        cpu = parse_kv((scope / "cpu.stat").read_text())
        mem = parse_kv((scope / "memory.events").read_text())
    except OSError:
        return None
    out = {
        "nr_periods": cpu.get("nr_periods", 0),
        "nr_throttled": cpu.get("nr_throttled", 0),
        "throttled_usec": cpu.get("throttled_usec", 0),
        "oom_kill": mem.get("oom_kill", 0),
    }
    out.update(read_memory(scope))
    return out


def _read_int(path: Path) -> int | None:
    """An integer cgroup file; None if missing or "max"."""
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def read_memory(scope: Path) -> dict:
    """memory.current, memory.max and selected memory.stat fields (D-175). anon is
    the memory the methods see (`mem_anon_bytes`); docker stats memory also counts
    page cache and reclaimable slab (D-168, D-174)."""
    try:
        stat = parse_kv((scope / "memory.stat").read_text())
    except OSError:
        stat = {}
    return {
        "memory_current": _read_int(scope / "memory.current"),
        "memory_max": _read_int(scope / "memory.max"),
        **{k: stat.get(k) for k in MEMORY_STAT_FIELDS},
    }


class RunMonitors(hostmon.Recorder):
    def _stats_loop(self) -> None:
        with (
            (self.out / "docker_stats.csv").open("w", newline="") as f,
            (self.out / "cgroup.csv").open("w", newline="") as g,
        ):
            f.write(recorder.docker_csv_header())
            cg = csv.writer(g, lineterminator="\n")
            cg.writerow(CGROUP_COLUMNS)
            while not self._stop.is_set():
                tick = time.time()
                stats = subprocess.run(STATS_ARGV, capture_output=True, text=True).stdout
                ps = subprocess.run(PS_ARGV, capture_output=True, text=True).stdout
                ts = time.time()
                ps_lines, ids = parse_ps(ps.splitlines())
                cgroups = {name: read_cgroup(cid) for name, cid in sorted(ids.items())}
                anon = {n: v["anon"] for n, v in cgroups.items() if v and v["anon"] is not None}
                samples = recorder.merge_docker_sample(
                    ts, ps_lines, parse_stats(stats.splitlines()), anon
                )
                f.write(recorder.docker_csv_rows(samples))
                f.flush()
                for name, values in cgroups.items():
                    if values is not None:
                        cg.writerow([f"{ts:.3f}", name, *("" if v is None else v
                                                          for v in values.values())])  # fmt: skip
                g.flush()
                self._stop.wait(max(0.0, self.interval_s - (time.time() - tick)))
