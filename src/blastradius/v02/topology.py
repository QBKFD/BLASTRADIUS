"""v0.2 names, ports and edges (V02_DESIGN.md "Topology", D-176).

One Toxiproxy proxy per edge. A client span's callee is found from the proxy
port it dials, as in v0.1 (D-131).
"""

from __future__ import annotations

COMPONENTS = ("gateway", "checker", "retriever", "mock_llm", "redis", "worker")
ENTRY = "gateway"
CALLEES: dict[str, tuple[str, ...]] = {
    "gateway": ("redis", "checker", "mock_llm"),
    "checker": ("retriever",),
    "retriever": ("redis",),
    "worker": ("redis", "mock_llm", "retriever"),
    "mock_llm": (),
    "redis": (),
}
TRACED = ("gateway", "checker", "retriever", "mock_llm", "worker")
JOBS = {c: c for c in TRACED}

# Service ports inside the compose network.
SERVICE_PORTS = {
    "gateway": 8000,
    "checker": 8001,
    "mock_llm": 8002,
    "retriever": 8003,
    "worker": 8004,
    "redis": 6379,
}
# Admin ports, published on 127.0.0.1 only (D-077); not traced, not in metrics.
ADMIN_PORTS = {
    "gateway": 19001,
    "checker": 19002,
    "mock_llm": 19003,
    "retriever": 19004,
    "worker": 19005,
}

# Toxiproxy proxies: name -> (listen port, callee, caller).
PROXIES: dict[str, tuple[int, str, str]] = {
    "gateway": (18080, "gateway", "loadgen"),
    "gw_redis": (16379, "redis", "gateway"),
    "gw_checker": (18001, "checker", "gateway"),
    "gw_llm": (18002, "mock_llm", "gateway"),
    "checker_retriever": (18003, "retriever", "checker"),
    "retriever_redis": (16380, "redis", "retriever"),
    "worker_redis": (16381, "redis", "worker"),
    "worker_retriever": (18004, "retriever", "worker"),
    "worker_llm": (18005, "mock_llm", "worker"),
}
TARGET_PORTS = {port: callee for port, callee, _ in PROXIES.values() if callee != "gateway"}


def proxies_to(callee: str) -> list[str]:
    """Names of the proxies in front of a component (used for G05 and G06)."""
    return sorted(name for name, (_, c, _) in PROXIES.items() if c == callee)


def toxiproxy_config() -> list[dict]:
    """deploy/v02/toxiproxy.json as data (a unit test keeps the file equal)."""
    return [
        {
            "name": name,
            "listen": f"0.0.0.0:{port}",
            "upstream": f"{callee}:{SERVICE_PORTS[callee]}",
            "enabled": True,
        }
        for name, (port, callee, _) in PROXIES.items()
    ]


def proxy_url(name: str) -> str:
    return f"http://toxiproxy:{PROXIES[name][0]}"


def client_target(attributes: dict) -> str | None:
    """Component a client span calls (as rca.topology.client_target, v0.2 ports)."""
    from urllib.parse import urlsplit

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
    """Compose service for a container name (`blastradius-<service>-1`)."""
    base = name.removeprefix("blastradius-")
    base = base.rsplit("-", 1)[0] if base.rsplit("-", 1)[-1].isdigit() else base
    return base if base in COMPONENTS else None
