"""Real implementations of the v0.2 injector interfaces: admin ports, runtime
config files, Toxiproxy toxics, netem through a tc sidecar container, and the
post-run qdisc check (D-175, D-177)."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

import httpx

from blastradius.injector.docker import ComposeControl, Runner, run_command
from blastradius.v02 import topology

# (kind, variant) -> file under deploy/v02/; kind -> runtime file under runtime/v02/.
SOURCE_FILES = {
    ("gateway", "normal"): "gateway/gateway.yaml",
    ("gateway", "bad"): "gateway/gateway_bad.yaml",
    ("checker", "normal"): "checker/policy.yaml",
    ("retriever", "normal"): "retriever/index.yaml",
    ("retriever", "empty"): "retriever/index_empty.yaml",
}
RUNTIME_FILES = {
    "gateway": "gateway/gateway.yaml",
    "checker": "checker/policy.yaml",
    "retriever": "retriever/index.yaml",
}
NETNS_IFACE = "eth0"


class HttpAdmin:
    def __init__(
        self,
        client: httpx.AsyncClient,
        host: str = "127.0.0.1",
        health_urls: dict[str, str] | None = None,
    ) -> None:
        self.client = client
        self.base = {s: f"http://{host}:{p}" for s, p in topology.ADMIN_PORTS.items()}
        self.health_urls = health_urls or {
            "gateway": f"http://{host}:{topology.PROXIES['gateway'][0]}/healthz"
        }

    async def get(self, service: str, path: str) -> dict:
        resp = await self.client.get(self.base[service] + path)
        resp.raise_for_status()
        return resp.json()

    async def post(self, service: str, path: str, body: dict | None = None) -> dict:
        resp = await self.client.post(self.base[service] + path, json=body or {})
        resp.raise_for_status()
        return resp.json()

    async def healthy(self, service: str) -> bool:
        try:
            resp = await self.client.get(self.health_urls[service], timeout=2.0)
        except httpx.HTTPError:
            return False
        return resp.status_code == 200


class FileStore:
    """Copies a config variant over the runtime file with an atomic rename. The
    containers mount the runtime directory, not the file (as v0.1's F6)."""

    def __init__(self, source_dir: Path, runtime_dir: Path) -> None:
        self.source_dir = source_dir
        self.runtime_dir = runtime_dir

    def runtime_file(self, kind: str) -> Path:
        return self.runtime_dir / RUNTIME_FILES[kind]

    def install(self, kind: str, name: str) -> None:
        src = self.source_dir / SOURCE_FILES[(kind, name)]
        dst = self.runtime_file(kind)
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=".cfg-")
        os.close(fd)
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)

    def sha256(self, kind: str, name: str) -> str:
        return hashlib.sha256(
            (self.source_dir / SOURCE_FILES[(kind, name)]).read_bytes()
        ).hexdigest()


class ToxiproxyToxics:
    def __init__(self, client: httpx.AsyncClient, base_url: str = "http://127.0.0.1:8474") -> None:
        self.client = client
        self.base = base_url.rstrip("/")

    async def add(self, proxy: str, name: str, toxic_type: str, attributes: dict) -> None:
        body = {
            "name": name,
            "type": toxic_type,
            "stream": "downstream",
            "toxicity": 1.0,
            "attributes": attributes,
        }
        resp = await self.client.post(f"{self.base}/proxies/{proxy}/toxics", json=body)
        resp.raise_for_status()

    async def remove(self, proxy: str, name: str) -> None:
        resp = await self.client.delete(f"{self.base}/proxies/{proxy}/toxics/{name}")
        resp.raise_for_status()

    async def names(self, proxy: str) -> list[str]:
        resp = await self.client.get(f"{self.base}/proxies/{proxy}/toxics")
        resp.raise_for_status()
        return [t["name"] for t in resp.json()]


class NetnsError(RuntimeError):
    pass


SIDECAR_IMAGE = "blastradius-app:v02"  # app image with iproute2 (deploy/Dockerfile, D-177)


class SidecarTc:
    """`tc` in a throwaway sidecar container (D-177; no sudoers change, no host
    tool). For a service, the sidecar joins that container's network namespace
    (`--network container:<id>`) with NET_ADMIN and runs as root inside the
    sidecar only; nothing outside that namespace changes. The host's root
    namespace is read with `--network host` and no added capability."""

    def __init__(
        self,
        containers: ComposeControl,
        runner: Runner = run_command,
        image: str = SIDECAR_IMAGE,
        iface: str = NETNS_IFACE,
    ) -> None:
        self.containers = containers
        self.runner = runner
        self.image = image
        self.iface = iface

    def argv(self, network: str, args: list[str], net_admin: bool) -> list[str]:
        caps = ["--cap-add", "NET_ADMIN"] if net_admin else []
        return [
            "docker", "run", "--rm", "--network", network, *caps,
            "--user", "0", "--entrypoint", "tc", self.image, *args,
        ]  # fmt: skip

    async def _run(self, network: str, args: list[str], net_admin: bool) -> str:
        argv = self.argv(network, args, net_admin)
        res = await self.runner(argv)
        if res.returncode != 0:
            raise NetnsError(f"{' '.join(argv)} failed ({res.returncode}): {res.stderr.strip()}")
        return res.stdout

    async def _network(self, service: str) -> str:
        try:
            state = await self.containers.state(service)
        except Exception as exc:
            raise NetnsError(f"{service}: {exc}") from exc
        if state.status != "running":
            # A sidecar cannot join the namespace of a stopped container.
            raise NetnsError(f"{service} is not running ({state.status})")
        return "container:" + await self.containers.container_id(service)

    async def add_netem_loss(self, service: str, loss_pct: float) -> None:
        args = ["qdisc", "add", "dev", self.iface, "root", "netem", "loss", f"{loss_pct:g}%"]
        await self._run(await self._network(service), args, net_admin=True)

    async def delete_root_qdisc(self, service: str) -> None:
        args = ["qdisc", "del", "dev", self.iface, "root"]
        await self._run(await self._network(service), args, net_admin=True)

    async def qdiscs(self, service: str) -> str:
        return await self._run(await self._network(service), ["qdisc", "show"], net_admin=False)

    async def host_qdiscs(self) -> str:
        return await self._run("host", ["qdisc", "show"], net_admin=False)


async def qdisc_check(netns: SidecarTc, services: tuple[str, ...] = ("redis",)) -> dict:
    """Post-run check (D-175, D-177): qdiscs in the host's root namespace and in each
    listed container's namespace. `netem_left` is True if any shows netem; a
    namespace that cannot be read is reported and counts as not clean."""
    out: dict = {"host": None, "containers": {}, "errors": []}
    try:
        out["host"] = await netns.host_qdiscs()
    except NetnsError as exc:
        out["errors"].append(f"host: {exc}")
    for s in services:
        try:
            out["containers"][s] = await netns.qdiscs(s)
        except NetnsError as exc:
            out["errors"].append(f"{s}: {exc}")
    texts = [out["host"] or "", *out["containers"].values()]
    out["netem_left"] = any("netem" in t for t in texts)
    out["clean"] = not out["netem_left"] and not out["errors"]
    return out
