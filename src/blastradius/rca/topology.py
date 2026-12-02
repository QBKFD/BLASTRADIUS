"""Topology description given to the RCA methods (D-131).

This is the only system knowledge the methods get: component names, who calls
whom, and how to tell from a client span which component it calls. It contains no
fault information. Stage 5 replaces this file for PROMPTWALL (PLAN.md).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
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


# --- topology objects (D-179) ---------------------------------------------
#
# The module constants above are the v0.1 system and stay as they were. A view
# carries a Topology (recording.load_view(..., topology=...)); every method reads
# components, callees, jobs and ports from it. V01 is the default, so v0.1 code
# paths and results are unchanged; V02 is chosen explicitly for v0.2 recordings.


@dataclass(frozen=True)
class Topology:
    name: str
    components: tuple[str, ...]
    entry: str
    callees: dict = field(hash=False)
    traced: tuple[str, ...]
    jobs: dict = field(hash=False)
    target_ports: dict = field(hash=False)
    container_re: re.Pattern = field(hash=False)
    describe_text: str
    # Order in which the rule baseline evaluates components (evidence order only).
    rule_order: tuple[str, ...]

    def client_target(self, attributes: dict) -> str | None:
        return _target(attributes, self.target_ports)

    def container_component(self, name: str) -> str | None:
        m = self.container_re.match(name)
        return m.group(1) if m else None

    def describe(self) -> str:
        return self.describe_text

    def descendants(self, c: str) -> set[str]:
        """Every component reachable from c through calls."""
        seen: set[str] = set()
        todo = list(self.callees.get(c, ()))
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                todo.extend(self.callees.get(x, ()))
        return seen


def _target(attributes: dict, ports: dict) -> str | None:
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
    return ports.get(port) if port is not None else None


V01 = Topology(
    name="v0.1",
    components=COMPONENTS,
    entry=ENTRY,
    callees=CALLEES,
    traced=TRACED,
    jobs=JOBS,
    target_ports=TARGET_PORTS,
    container_re=_CONTAINER_RE,
    describe_text=describe(),
    rule_order=(*CALLEES[ENTRY], ENTRY),
)


def _v02() -> Topology:
    from blastradius.v02 import topology as t

    comps = t.COMPONENTS
    callees = {c: t.CALLEES.get(c, ()) for c in comps}
    ports = dict(t.TARGET_PORTS)
    lines = [
        "Components: " + ", ".join(comps) + f". Entry point: {t.ENTRY}.",
        "Calls: " + "; ".join(f"{c} calls {', '.join(v)}" for c, v in callees.items() if v) + ".",
        "Per request the gateway increments a counter in redis, calls checker (which asks "
        "retriever for the similarity of the prompt to known attacks; retriever keeps a "
        "cache in redis), then (only if the checker allows the request) mock_llm, then "
        "adds an audit event to a redis stream. The worker reads audit events from that "
        "stream on its own schedule and, per event, calls mock_llm and retriever.",
        "Components with their own server spans and Prometheus metrics: "
        + ", ".join(c for c in t.TRACED if c != "worker")
        + ". worker has consumer spans and its own metrics (queue depth, processed and "
        "failed messages) but no server spans. redis has neither; it is seen only "
        "through client spans and (when available) container stats.",
        "Prometheus job per component: " + ", ".join(f"{c}={j}" for c, j in t.JOBS.items()) + ".",
        "All calls between components go through a TCP proxy, so client spans name the "
        "proxy as server; the callee is identified by port: "
        + ", ".join(f"{p} -> {c}" for p, c in sorted(ports.items()))
        + ". A client span with db.system=redis calls redis.",
    ]
    names = "|".join(sorted(comps, key=len, reverse=True))
    return Topology(
        name="v0.2",
        components=comps,
        entry=t.ENTRY,
        callees=callees,
        traced=t.TRACED,
        jobs=dict(t.JOBS),
        target_ports=ports,
        container_re=re.compile(rf"^(?:[a-z0-9_.-]+-)?({names})(?:-\d+)?$"),
        describe_text="\n".join(lines),
        rule_order=("redis", "retriever", "checker", "mock_llm", "worker", "gateway"),
    )


V02 = _v02()
TOPOLOGIES = {V01.name: V01, V02.name: V02}
