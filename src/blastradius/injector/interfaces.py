"""What the injector needs from the system. Implemented by real clients or fakes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ContainerState:
    status: str  # docker state: "running", "exited", ...
    exit_code: int | None = None
    healthy: bool | None = None  # None if the container has no health check


class ContainerControl(Protocol):
    """docker CLI operations on compose services. Implemented in stage 2."""

    async def stop(self, service: str) -> None: ...

    async def start(self, service: str) -> None: ...

    async def kill(self, service: str, signal: str) -> None: ...

    async def restart(self, service: str, timeout_s: int) -> None: ...

    async def state(self, service: str) -> ContainerState: ...

    async def exec_detached(self, service: str, argv: list[str]) -> None: ...

    async def exec(self, service: str, argv: list[str]) -> int: ...

    async def top(self, service: str) -> list[str]: ...


class AdminApi(Protocol):
    """Admin ports of checker and mock_llm, and health checks."""

    async def llm_set_fault(self, mode: dict) -> dict: ...

    async def llm_get_fault(self) -> dict: ...

    async def llm_reset(self) -> dict: ...

    async def checker_reload(self) -> bool: ...

    async def checker_config(self) -> dict: ...

    async def healthy(self, service: str) -> bool: ...


class PolicyStore(Protocol):
    """The checker policy file the container reads."""

    def install(self, name: str) -> None: ...

    def sha256(self, name: str) -> str: ...


class RedisProbe(Protocol):
    async def ping(self) -> bool: ...


@dataclass
class InjectorContext:
    containers: ContainerControl
    admin: AdminApi
    policies: PolicyStore
    redis: RedisProbe
