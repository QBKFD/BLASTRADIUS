"""ContainerControl over the docker CLI, for the compose project in deploy/.

Every call is one docker command run as a subprocess. The command runner is
injectable so unit tests check the exact argv and the parsing without docker.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from blastradius.injector.interfaces import ContainerState

COMPOSE_FILE = "deploy/compose.yaml"
PROJECT = "blastradius"


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str]], Awaitable[CommandResult]]


async def run_command(argv: list[str], timeout_s: float = 60.0) -> CommandResult:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return CommandResult(proc.returncode or 0, out.decode(), err.decode())


class DockerError(RuntimeError):
    pass


def parse_inspect_state(inspect_json: str) -> ContainerState:
    """State from `docker inspect <id>` output (a JSON list with one object)."""
    items = json.loads(inspect_json)
    if not items:
        raise DockerError("container not found")
    st = items[0]["State"]
    health = (st.get("Health") or {}).get("Status")
    return ContainerState(
        status=st["Status"],
        exit_code=None if st["Status"] == "running" else int(st.get("ExitCode", 0)),
        healthy=None if health is None else health == "healthy",
    )


def parse_top(output: str) -> list[str]:
    """Process command lines from `docker top <id> -o pid,args`: header and PID
    column dropped. Docker needs a PID column in the ps options; `-o args` alone
    fails with "Couldn't find PID field in ps output"."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    return [ln.split(None, 1)[1] if " " in ln else "" for ln in lines[1:]]


class ComposeControl:
    """Implements interfaces.ContainerControl."""

    def __init__(
        self,
        runner: Runner = run_command,
        compose_file: str = COMPOSE_FILE,
        project: str = PROJECT,
    ) -> None:
        self.runner = runner
        self.compose = ["docker", "compose", "-p", project, "-f", compose_file]
        self.project = project

    async def _ok(self, argv: list[str]) -> CommandResult:
        res = await self.runner(argv)
        if res.returncode != 0:
            raise DockerError(f"{' '.join(argv)} failed ({res.returncode}): {res.stderr.strip()}")
        return res

    async def container_id(self, service: str) -> str:
        res = await self._ok([*self.compose, "ps", "-a", "-q", service])
        ids = res.stdout.split()
        if len(ids) != 1:
            raise DockerError(f"expected one container for {service}, got {ids}")
        return ids[0]

    async def stop(self, service: str) -> None:
        await self._ok([*self.compose, "stop", service])

    async def start(self, service: str) -> None:
        await self._ok([*self.compose, "start", service])

    async def kill(self, service: str, signal: str) -> None:
        await self._ok([*self.compose, "kill", "-s", signal, service])

    async def restart(self, service: str, timeout_s: int) -> None:
        """Graceful restart: SIGTERM, up to `timeout_s` to exit, then start (v0.2 C2)."""
        await self._ok([*self.compose, "restart", "-t", str(timeout_s), service])

    async def state(self, service: str) -> ContainerState:
        cid = await self.container_id(service)
        res = await self._ok(["docker", "inspect", cid])
        return parse_inspect_state(res.stdout)

    async def exec_detached(self, service: str, argv: list[str]) -> None:
        await self._ok([*self.compose, "exec", "-d", "-T", service, *argv])

    async def exec(self, service: str, argv: list[str]) -> int:
        res = await self.runner([*self.compose, "exec", "-T", service, *argv])
        return res.returncode

    async def top(self, service: str) -> list[str]:
        cid = await self.container_id(service)
        res = await self._ok(["docker", "top", cid, "-o", "pid,args"])
        return parse_top(res.stdout)
