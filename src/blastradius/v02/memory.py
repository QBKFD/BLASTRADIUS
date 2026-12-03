"""Anonymous memory ballast for fault G14 (worker memory_saturation).

Grows the process's anonymous memory until the container's cgroup `anon` reaches
`fraction` of `memory.max`, over `ramp_s` seconds, then holds it until released.
Every page is written, so the memory is resident (a zero-filled bytearray alone
could stay unbacked).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

CGROUP_DIR = Path("/sys/fs/cgroup")
PAGE = 4096
CHUNK = 8 * 1024 * 1024


def parse_memory_stat(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


@dataclass(frozen=True)
class CgroupMemory:
    anon: int
    limit: int | None  # None when memory.max is "max"


def read_cgroup_memory(root: Path = CGROUP_DIR) -> CgroupMemory:
    """The container's own cgroup (cgroup v2, namespaced: the root is the container)."""
    stat = parse_memory_stat((root / "memory.stat").read_text())
    raw = (root / "memory.max").read_text().strip()
    return CgroupMemory(anon=stat.get("anon", 0), limit=None if raw == "max" else int(raw))


def touched(n: int) -> bytearray:
    buf = bytearray(n)
    for i in range(0, n, PAGE):
        buf[i] = 1
    return buf


class Ballast:
    def __init__(
        self,
        reader: Callable[[], CgroupMemory] = read_cgroup_memory,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        chunk: int = CHUNK,
    ) -> None:
        self.reader = reader
        self.sleep = sleep
        self.chunk = chunk
        self.held: list[bytearray] = []
        self.target_fraction: float | None = None
        self.task: asyncio.Task | None = None
        self.reached = False

    @property
    def held_bytes(self) -> int:
        return sum(len(b) for b in self.held)

    def start(self, fraction: float, ramp_s: float) -> None:
        if not 0 < fraction < 1:
            raise ValueError("fraction must be between 0 and 1")
        self.release()
        self.target_fraction = fraction
        self.task = asyncio.ensure_future(self._grow(fraction, ramp_s))

    async def _grow(self, fraction: float, ramp_s: float) -> None:
        mem = self.reader()
        if mem.limit is None:
            raise RuntimeError("memory.max is unlimited; no target")
        need = int(fraction * mem.limit) - mem.anon
        steps = max(1, -(-need // self.chunk)) if need > 0 else 0
        pause = ramp_s / steps if steps else 0.0
        while True:
            mem = self.reader()
            left = int(fraction * mem.limit) - mem.anon
            if left <= 0:
                break
            self.held.append(touched(min(self.chunk, left)))
            await self.sleep(pause)
        self.reached = True

    def release(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.task = None
        self.held.clear()
        self.target_fraction = None
        self.reached = False

    def describe(self) -> dict:
        mem = None
        with contextlib.suppress(OSError, RuntimeError):
            mem = self.reader()
        return {
            "mode": "none" if self.target_fraction is None else "ballast",
            "fraction": self.target_fraction,
            "held_bytes": self.held_bytes,
            "reached": self.reached,
            "anon_bytes": None if mem is None else mem.anon,
            "limit_bytes": None if mem is None else mem.limit,
        }
