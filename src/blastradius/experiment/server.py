"""Real implementations of the runner's dependencies on the server: the load
generator in its container, the exporter (Jaeger, Prometheus, docker inspect)
and the injector context. Unit tests use fakes instead; this module is exercised
by the debug runs."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx

from blastradius.experiment import recorder
from blastradius.experiment.schedule import PlannedRun
from blastradius.injector.clients import ExecRedisProbe, FilePolicyStore, HttpAdmin
from blastradius.injector.docker import ComposeControl
from blastradius.injector.interfaces import InjectorContext
from blastradius.jaeger import JaegerClient
from blastradius.scripts import hostmon

COMPOSE = ["docker", "compose", "-p", "blastradius", "-f", "deploy/compose.yaml"]
PROMETHEUS = "http://127.0.0.1:9090"
JAEGER = "http://127.0.0.1:16686"
GATEWAY_HEALTH = "http://127.0.0.1:18080/healthz"


class _Handle:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    async def wait(self) -> dict:
        out, err = await self.proc.communicate()
        if self.proc.returncode != 0:
            raise RuntimeError(f"loadgen failed ({self.proc.returncode}): {err.decode()[-500:]}")
        return json.loads(out.decode())


class ComposeLoadgen:
    """`loadgen run` inside the loadgen container; log in out/loadgen/ (D-105)."""

    def __init__(
        self, repo: Path, compose: list[str] | None = None, prompts: str | None = None
    ) -> None:
        self.repo = repo
        self.compose = compose or COMPOSE
        self.prompts = prompts  # path inside the loadgen container; None: loadgen default

    def log_name(self, run: PlannedRun) -> str:
        return f"run-{run.run_id}.csv.gz"

    def log_path(self, run: PlannedRun) -> Path:
        return self.repo / "out" / "loadgen" / self.log_name(run)

    async def start(self, run: PlannedRun, rate: float, spike: dict | None = None) -> _Handle:
        argv = [
            *self.compose, "exec", "-T", "loadgen", "python", "-m", "blastradius.loadgen", "run",
            "--rate", str(rate), "--duration", f"{run.loadgen_duration_s:.3f}",
            "--seed", str(run.load_seed), "--out", f"/out/{self.log_name(run)}",
        ]  # fmt: skip
        if self.prompts:
            argv += ["--prompts", self.prompts]
        if spike:
            argv += [
                "--spike-start", str(spike["start_s"]),
                "--spike-duration", str(spike["duration_s"]),
                "--spike-factor", str(spike["factor"]),
            ]  # fmt: skip
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.repo,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return _Handle(proc)


class ServerExporter:
    def __init__(self, repo: Path, timeout_s: float = 120.0) -> None:
        self.repo = repo
        self.timeout_s = timeout_s

    def _export_sync(self, run_dir: Path, start: float, end: float) -> dict:
        with httpx.Client(timeout=self.timeout_s) as http:
            jaeger = JaegerClient(http, JAEGER)

            def query(expr: str, t: float) -> dict:
                resp = http.get(
                    PROMETHEUS + "/api/v1/query", params={"query": expr, "time": f"{t:.3f}"}
                )
                resp.raise_for_status()
                return resp.json()

            n_traces = recorder.export_traces(
                jaeger.find_traces_raw, jaeger.get_trace_raw, start, end,
                run_dir / "traces.jsonl.gz",
            )  # fmt: skip
            metrics = recorder.export_metrics(query, start, end, run_dir / "metrics.json.gz")
        return {"traces_written": n_traces, "metrics": metrics}

    async def export(self, run_dir: Path, start: float, end: float) -> dict:
        return await asyncio.to_thread(self._export_sync, run_dir, start, end)

    async def describe_images(self) -> dict:
        """Image ID per compose service, from the running containers."""
        states = await asyncio.to_thread(hostmon.container_states)
        out = {}
        for s in states:
            raw = subprocess.run(
                ["docker", "inspect", "--format", "{{.Image}}", s.id],
                capture_output=True, text=True, check=True,
            ).stdout.strip()  # fmt: skip
            out[hostmon.service_name(s.name)] = raw
        return dict(sorted(out.items()))

    async def container_states(self) -> list:
        return await asyncio.to_thread(hostmon.container_states)


def injector_context(repo: Path, http: httpx.AsyncClient) -> InjectorContext:
    containers = ComposeControl(compose_file=str(repo / "deploy" / "compose.yaml"))
    admin = HttpAdmin(http, health_urls={"gateway": GATEWAY_HEALTH})
    policies = FilePolicyStore(repo / "deploy" / "checker", repo / "runtime" / "checker")
    return InjectorContext(containers, admin, policies, ExecRedisProbe(containers))


def is_frozen(repo: Path, tag: str) -> bool:
    """True if `tag` exists and is an ancestor of (or equal to) HEAD, and the
    tracked files are clean (D-042)."""
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", tag, "HEAD"], cwd=repo, capture_output=True
    )
    return ancestor.returncode == 0 and not git_sha(repo).endswith("-dirty")


def git_sha(repo: Path) -> str:
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=repo, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    return sha + ("-dirty" if dirty else "")


class JaegerNotReady(RuntimeError):
    pass


def jaeger_restarter(
    http: httpx.AsyncClient, timeout_s: float = 60.0, compose: list[str] | None = None
):
    """Restart the jaeger container and wait until its query API answers."""
    compose = compose or COMPOSE

    async def restart() -> None:
        proc = await asyncio.create_subprocess_exec(
            *compose, "restart", "jaeger",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise JaegerNotReady(f"restart failed: {err.decode()[-300:]}")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            try:
                resp = await http.get(JAEGER + "/api/v3/services", timeout=2.0)
                if resp.status_code == 200:
                    await asyncio.sleep(3.0)  # OTLP receiver starts with the query API
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1.0)
        raise JaegerNotReady("query API not answering after restart")

    return restart


# D-164: a test connection through every Toxiproxy proxy, from inside the compose
# network (only the gateway proxy is published on the host). 1 s per proxy.
PROBE_SCRIPT = r"""
import json, socket, sys, time
out = {}
host = sys.argv[2] if len(sys.argv) > 2 else "toxiproxy"
for name, port in json.loads(sys.argv[1]):
    redis = name == "redis" or name.endswith("_redis")  # v0.2: gw_redis, retriever_redis, ...
    msg = b"*1\r\n$4\r\nPING\r\n" if redis else b"GET /healthz HTTP/1.0\r\nHost: p\r\n\r\n"
    want = b"+PONG" if redis else b" 200 "
    deadline = time.monotonic() + 1.0
    ok = False
    try:
        s = socket.create_connection((host, port), timeout=1.0)
        s.settimeout(max(0.01, deadline - time.monotonic()))
        s.sendall(msg)
        data = b""
        while want not in data and time.monotonic() < deadline:
            chunk = s.recv(256)
            if not chunk:
                break
            data += chunk
        ok = want in data and time.monotonic() <= deadline
        s.close()
    except OSError:
        ok = False
    out[name] = ok
print(json.dumps(out))
"""


def proxy_prober(toxiproxy, compose: list[str] | None = None):
    compose = compose or COMPOSE

    async def probe() -> dict[str, bool]:
        proxies = await toxiproxy.proxies()
        targets = [
            [name, int(p["listen"].rsplit(":", 1)[1])] for name, p in sorted(proxies.items())
        ]
        proc = await asyncio.create_subprocess_exec(
            *compose, "exec", "-T", "loadgen", "python", "-c", PROBE_SCRIPT, json.dumps(targets),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        out, _ = await proc.communicate()
        try:
            return {k: bool(v) for k, v in json.loads(out.decode()).items()}
        except (ValueError, AttributeError):
            return {name: False for name, _ in targets}

    return probe
