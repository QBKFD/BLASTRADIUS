from __future__ import annotations

import json

import pytest

from blastradius.injector.docker import (
    CommandResult,
    ComposeControl,
    DockerError,
    parse_inspect_state,
    parse_top,
)

COMPOSE = ["docker", "compose", "-p", "blastradius", "-f", "deploy/compose.yaml"]


class FakeRunner:
    def __init__(self, responses: dict[str, CommandResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.responses = responses or {}

    async def __call__(self, argv: list[str]) -> CommandResult:
        self.calls.append(argv)
        for key, res in self.responses.items():
            if key in " ".join(argv):
                return res
        return CommandResult(0, "", "")


def _inspect(status: str, exit_code: int = 0, health: str | None = None) -> str:
    state = {"Status": status, "ExitCode": exit_code}
    if health:
        state["Health"] = {"Status": health}
    return json.dumps([{"State": state}])


def test_parse_inspect_state() -> None:
    st = parse_inspect_state(_inspect("exited", 137))
    assert (st.status, st.exit_code, st.healthy) == ("exited", 137, None)
    st = parse_inspect_state(_inspect("running", 0, "healthy"))
    assert (st.status, st.exit_code, st.healthy) == ("running", None, True)
    assert parse_inspect_state(_inspect("running", 0, "starting")).healthy is False
    with pytest.raises(DockerError):
        parse_inspect_state("[]")


def test_parse_top_drops_header() -> None:
    out = (
        "PID   COMMAND\n4425  python -m blastradius.checker\n"
        "9001  stress-ng --cpu 2 --timeout 150s\n"
    )
    assert parse_top(out) == ["python -m blastradius.checker", "stress-ng --cpu 2 --timeout 150s"]


@pytest.mark.parametrize(
    ("method", "args", "argv"),
    [
        ("stop", ("redis",), [*COMPOSE, "stop", "redis"]),
        ("start", ("redis",), [*COMPOSE, "start", "redis"]),
        ("kill", ("checker", "KILL"), [*COMPOSE, "kill", "-s", "KILL", "checker"]),
        (
            "exec_detached",
            ("checker", ["stress-ng", "--cpu", "2"]),
            [*COMPOSE, "exec", "-d", "-T", "checker", "stress-ng", "--cpu", "2"],
        ),
    ],
)
async def test_commands(method, args, argv) -> None:
    runner = FakeRunner()
    await getattr(ComposeControl(runner), method)(*args)
    assert runner.calls == [argv]


async def test_failed_command_raises() -> None:
    runner = FakeRunner({"stop redis": CommandResult(1, "", "no such service")})
    with pytest.raises(DockerError, match="no such service"):
        await ComposeControl(runner).stop("redis")


async def test_exec_returns_exit_code_without_raising() -> None:
    runner = FakeRunner({"redis-cli": CommandResult(1, "", "service redis is not running")})
    assert await ComposeControl(runner).exec("redis", ["redis-cli", "ping"]) == 1
    assert runner.calls == [[*COMPOSE, "exec", "-T", "redis", "redis-cli", "ping"]]


async def test_state_and_top_resolve_container_id() -> None:
    runner = FakeRunner(
        {
            "ps -a -q checker": CommandResult(0, "abc123\n", ""),
            "inspect abc123": CommandResult(0, _inspect("exited", 137), ""),
            "top abc123": CommandResult(0, "PID COMMAND\n12 stress-ng\n", ""),
        }
    )
    control = ComposeControl(runner)
    assert (await control.state("checker")).exit_code == 137
    assert await control.top("checker") == ["stress-ng"]
    assert ["docker", "inspect", "abc123"] in runner.calls
    assert ["docker", "top", "abc123", "-o", "pid,args"] in runner.calls


async def test_container_id_requires_exactly_one() -> None:
    runner = FakeRunner({"ps -a -q": CommandResult(0, "a\nb\n", "")})
    with pytest.raises(DockerError, match="expected one container"):
        await ComposeControl(runner).state("checker")
