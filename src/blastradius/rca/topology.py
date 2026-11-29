"""Topology description given to the RCA methods (D-131).

This is the only system knowledge the methods get: component names, who calls
whom, and how to tell from a client span which component it calls. It contains no
fault information. Stage 5 replaces this file for PROMPTWALL (PLAN.md).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

COMPONENTS = ("gateway", "checker", "mock_llm", "redis")
ENTRY = "gateway"
# Callees per caller. The gateway calls redis, then checker, then mock_llm.
CALLEES: dict[str, tuple[str, ...]] = {
    "gateway": ("redis", "checker", "mock_llm"),
    "checker": (),
    "mock_llm": (),
    "redis": (),
}
# Components that emit their own server spans and metrics.
TRACED = ("gateway", "checker", "mock_llm")
# Prometheus job per component (deploy/prometheus.yml).
JOBS = {"gateway": "gateway", "checker": "checker", "mock_llm": "mock_llm"}
# Client span target by URL port (Toxiproxy listen ports, deploy/toxiproxy.json).
TARGET_PORTS = {16379: "redis", 18001: "checker", 18002: "mock_llm"}

_CONTAINER_RE = re.compile(r"^(?:[a-z0-9_.-]+-)?(gateway|checker|mock_llm|redis)(?:-\d+)?$")


def client_target(attributes: dict) -> str | None:
    """Component a client span calls, from its standard attributes."""
    if attributes.get("db.system") == "redis":
        return "redis"
    url = attributes.get("url.full") or attributes.get("http.url")
    port = None
    if isinstance(url, str):
        try:
            port = urlsplit(url).port
        except ValueError:
            port = None
    if port is None:
        raw = attributes.get("server.port", attributes.get("net.peer.port"))
        port = int(raw) if isinstance(raw, int | str) and str(raw).isdigit() else None
    return TARGET_PORTS.get(port) if port is not None else None


def container_component(name: str) -> str | None:
    """Component for a docker container name: the compose service name, with or
    without the `<project>-` prefix and `-<n>` suffix (D-134)."""
    m = _CONTAINER_RE.match(name)
    return m.group(1) if m else None


def describe() -> str:
    """The topology description as text: the same facts every method gets (D-147,
    PLAN.md "RCA task definition"). The LLM method puts this in its prompt."""
    lines = [
        "Components: " + ", ".join(COMPONENTS) + f". Entry point: {ENTRY}.",
        "Calls: "
        + "; ".join(f"{c} calls {', '.join(v)}" for c, v in CALLEES.items() if v)
        + ". Per request the gateway calls redis first, then checker, then (only if "
        "the checker allows the request) mock_llm.",
        "Components with their own server spans and Prometheus metrics: "
        + ", ".join(TRACED)
        + ". redis has neither; it is seen only through the gateway's client spans "
        "and (when available) container stats.",
        "Prometheus job per component: " + ", ".join(f"{c}={j}" for c, j in JOBS.items()) + ".",
        "All calls between components go through a TCP proxy, so client spans name the "
        "proxy as server; the callee is identified by port: "
        + ", ".join(f"{p} -> {c}" for p, c in sorted(TARGET_PORTS.items()))
        + ". A client span with db.system=redis calls redis.",
    ]
    return "\n".join(lines)
