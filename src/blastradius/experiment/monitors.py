"""Host monitors for one experiment run: vmstat 1 s and docker stats about 2 s.

Reuses hostmon.Recorder for vmstat (unchanged, D-102) and replaces its docker
stats loop: `docker stats --no-stream` lists only running containers, but a run
must show a stopped container as a row with its state (RECORDING_FORMAT.md). Each
sample therefore also runs `docker ps -a` for the compose project.

Writes into `out`: vmstat.txt (as hostmon), docker_stats.csv (final format) and
memory_peak.json (as hostmon).
"""

from __future__ import annotations

import subprocess
import time

from blastradius.experiment import recorder
from blastradius.scripts import hostmon

PS_ARGV = [
    "docker",
    "ps",
    "-a",
    "--filter",
    "label=com.docker.compose.project=blastradius",
    "--format",
    "{{.Names}}\t{{.State}}",
]
STATS_ARGV = ["docker", "stats", "--no-stream", "--format", "{{json .}}"]


def parse_stats(lines: list[str]) -> dict[str, tuple[float, int, int]]:
    out = {}
    for line in lines:
        if hostmon.PROJECT_PREFIX not in line:
            continue
        row = hostmon.parse_docker_stats_line(0.0, line)
        out[row.name] = (row.cpu_pct, row.mem_bytes, row.mem_limit_bytes)
    return out


class RunMonitors(hostmon.Recorder):
    def _stats_loop(self) -> None:
        with (self.out / "docker_stats.csv").open("w", newline="") as f:
            f.write(recorder.docker_csv_header())
            while not self._stop.is_set():
                tick = time.time()
                stats = subprocess.run(STATS_ARGV, capture_output=True, text=True).stdout
                ps = subprocess.run(PS_ARGV, capture_output=True, text=True).stdout
                ts = time.time()
                samples = recorder.merge_docker_sample(
                    ts, ps.splitlines(), parse_stats(stats.splitlines())
                )
                f.write(recorder.docker_csv_rows(samples))
                f.flush()
                self._stop.wait(max(0.0, self.interval_s - (time.time() - tick)))
