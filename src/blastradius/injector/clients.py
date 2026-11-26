"""Real implementations of AdminApi, PolicyStore and RedisProbe."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

import httpx

POLICY_FILES = {"normal": "policy.yaml", "block_all": "policy_block_all.yaml"}


class HttpAdmin:
    def __init__(
        self,
        client: httpx.AsyncClient,
        checker_admin: str = "http://127.0.0.1:19002",
        llm_admin: str = "http://127.0.0.1:19003",
        health_urls: dict[str, str] | None = None,
    ) -> None:
        self.client = client
        self.checker_admin = checker_admin
        self.llm_admin = llm_admin
        self.health_urls = health_urls or {}

    async def _json(self, method: str, url: str, **kw) -> dict:
        resp = await self.client.request(method, url, **kw)
        resp.raise_for_status()
        return resp.json()

    async def llm_set_fault(self, mode: dict) -> dict:
        return await self._json("POST", self.llm_admin + "/admin/fault", json=mode)

    async def llm_get_fault(self) -> dict:
        return await self._json("GET", self.llm_admin + "/admin/fault")

    async def llm_reset(self) -> dict:
        return await self._json("POST", self.llm_admin + "/admin/reset")

    async def checker_reload(self) -> bool:
        resp = await self.client.post(self.checker_admin + "/admin/reload")
        return resp.status_code == 200

    async def checker_config(self) -> dict:
        return await self._json("GET", self.checker_admin + "/admin/config")

    async def healthy(self, service: str) -> bool:
        try:
            resp = await self.client.get(self.health_urls[service], timeout=2.0)
        except httpx.HTTPError:
            return False
        return resp.status_code == 200


class FilePolicyStore:
    """Copies a named policy over the runtime file with an atomic rename.

    The checker container mounts the runtime directory, not the file, so the
    rename is seen inside the container (a bind-mounted single file would keep
    the old inode).
    """

    def __init__(self, source_dir: Path, runtime_dir: Path) -> None:
        self.source_dir = source_dir
        self.runtime_dir = runtime_dir

    @property
    def runtime_file(self) -> Path:
        return self.runtime_dir / POLICY_FILES["normal"]

    def install(self, name: str) -> None:
        src = self.source_dir / POLICY_FILES[name]
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.runtime_dir, prefix=".policy-")
        os.close(fd)
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.runtime_file)

    def sha256(self, name: str) -> str:
        return hashlib.sha256((self.source_dir / POLICY_FILES[name]).read_bytes()).hexdigest()


class TcpRedisProbe:
    """PING sent directly to Redis (not through Toxiproxy)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6379, timeout_s: float = 1.0):
        self.host = host
        self.port = port
        self.timeout_s = timeout_s

    async def ping(self) -> bool:
        import redis.asyncio as aioredis
        from redis.exceptions import RedisError

        client = aioredis.Redis(
            host=self.host,
            port=self.port,
            socket_timeout=self.timeout_s,
            socket_connect_timeout=self.timeout_s,
        )
        try:
            return bool(await client.ping())
        except (RedisError, OSError):
            return False
        finally:
            await client.aclose()
