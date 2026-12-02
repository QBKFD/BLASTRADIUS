"""v0.2 retriever: embeddings and similarity search against a known-attack corpus,
with an embedding cache in Redis (V02_DESIGN.md).

The embedding is a hashed bag of words (deterministic, no model) plus a fixed CPU
cost, so a cache miss costs CPU. A Redis error or timeout falls back to computing
the embedding and skips the cache write; the fallback is recorded only on the span
(`retriever.cache`), as v0.1 kept outgoing call outcomes out of metrics (D-069).

The corpus comes from an index file reloaded through the admin port, so G09 is a
config change: an index with an empty corpus.

  python -m blastradius.v02.retriever
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import math
import re
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from pydantic import BaseModel

from blastradius.checker.scoring import cpu_work
from blastradius.common.env import env_float, env_int, env_opt_str, env_str
from blastradius.common.metrics import ServiceMetrics, install_healthz, install_metrics
from blastradius.common.telemetry import call_with_timeout, instrument_fastapi
from blastradius.v02 import topology
from blastradius.v02.gateway import REDIS_ERRORS, make_redis

SERVICE = "retriever"
DIM = 256
_WORD = re.compile(r"[a-z0-9]+")
DOC_TTL_S = 600


def embed(text: str, dim: int = DIM) -> list[float]:
    """Hashed bag of words and word pairs, L2-normalised."""
    words = _WORD.findall(text.lower())
    vec = [0.0] * dim
    for token in [*words, *(f"{a} {b}" for a, b in itertools.pairwise(words))]:
        h = hashlib.sha256(token.encode()).digest()
        idx = int.from_bytes(h[:4], "big") % dim
        vec[idx] += 1.0 if h[4] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else vec


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def pack(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack(raw: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


def cache_key(text: str) -> str:
    return "emb:" + hashlib.sha256(text.encode()).hexdigest()[:24]


class IndexFileError(ValueError):
    pass


@dataclass(frozen=True)
class Index:
    version: str
    corpus: tuple[str, ...]


def parse_index(raw: bytes) -> Index:
    try:
        data = yaml.safe_load(raw)
        corpus = tuple(str(x) for x in (data.get("corpus") or []))
        return Index(str(data["version"]), corpus)
    except (yaml.YAMLError, KeyError, TypeError, AttributeError) as exc:
        raise IndexFileError(f"invalid index: {exc}") from exc


@dataclass
class RetrieverSettings:
    port: int = topology.SERVICE_PORTS["retriever"]
    admin_port: int = topology.ADMIN_PORTS["retriever"]
    index_path: str = "/etc/retriever/index.yaml"
    redis_host: str = "toxiproxy"
    redis_port: int = topology.PROXIES["retriever_redis"][0]
    redis_timeout_s: float = 0.1
    cache_ttl_s: int = 60
    embed_iterations: int = 4000  # CPU cost of one embedding; calibrated on the server
    otlp_endpoint: str | None = None

    @classmethod
    def from_env(cls) -> RetrieverSettings:
        d = cls()
        return cls(
            port=env_int("RETRIEVER_PORT", d.port),
            admin_port=env_int("RETRIEVER_ADMIN_PORT", d.admin_port),
            index_path=env_str("RETRIEVER_INDEX_PATH", d.index_path),
            redis_host=env_str("RETRIEVER_REDIS_HOST", d.redis_host),
            redis_port=env_int("RETRIEVER_REDIS_PORT", d.redis_port),
            redis_timeout_s=env_float("RETRIEVER_REDIS_TIMEOUT_S", d.redis_timeout_s),
            cache_ttl_s=env_int("RETRIEVER_CACHE_TTL_S", d.cache_ttl_s),
            embed_iterations=env_int("RETRIEVER_EMBED_ITERATIONS", d.embed_iterations),
            otlp_endpoint=env_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
        )


class RetrieverState:
    def __init__(self, settings: RetrieverSettings) -> None:
        self.path = Path(settings.index_path)
        self.load()

    def load(self) -> None:
        raw = self.path.read_bytes()
        index = parse_index(raw)
        self.index = index
        self.index_sha256 = hashlib.sha256(raw).hexdigest()
        self.vectors = [embed(t) for t in index.corpus]


class SearchRequest(BaseModel):
    text: str


class IndexRequest(BaseModel):
    id: str
    text: str


def create_apps(
    settings: RetrieverSettings,
    redis: Any | None = None,
    provider: TracerProvider | None = None,
) -> tuple[FastAPI, FastAPI, RetrieverState]:
    state = RetrieverState(settings)
    holder: dict[str, Any] = {}
    if redis is not None:
        holder["redis"] = redis

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if "redis" in holder:
            yield
            return
        holder["redis"] = make_redis(
            settings.redis_host, settings.redis_port, settings.redis_timeout_s
        )
        try:
            yield
        finally:
            await holder["redis"].aclose()

    app = FastAPI(title="retriever", openapi_url=None, lifespan=lifespan)
    install_healthz(app)
    install_metrics(app, ServiceMetrics(SERVICE))

    async def vector(text: str) -> list[float]:
        """Cached embedding; on a miss or a Redis failure compute it (CPU)."""
        span = trace.get_current_span()
        r = holder["redis"]
        key = cache_key(text)
        try:
            raw = await call_with_timeout(lambda: r.get(key), settings.redis_timeout_s)
        except REDIS_ERRORS:
            span.set_attribute("retriever.cache", "error")
            cpu_work(text, settings.embed_iterations)
            return embed(text)
        if raw:
            span.set_attribute("retriever.cache", "hit")
            return unpack(raw)
        span.set_attribute("retriever.cache", "miss")
        cpu_work(text, settings.embed_iterations)
        vec = embed(text)
        with contextlib.suppress(*REDIS_ERRORS):
            await call_with_timeout(
                lambda: r.set(key, pack(vec), ex=settings.cache_ttl_s), settings.redis_timeout_s
            )
        return vec

    @app.post("/search")
    async def search(body: SearchRequest) -> dict:
        vec = await vector(body.text)
        best, match = 0.0, None
        for i, doc in enumerate(state.vectors):
            sim = cosine(vec, doc)
            if sim > best:
                best, match = sim, i
        trace.get_current_span().set_attribute("retriever.corpus_size", len(state.vectors))
        return {"similarity": round(best, 6), "match": match}

    @app.post("/index")
    async def index_doc(body: IndexRequest) -> JSONResponse:
        vec = await vector(body.text)
        r = holder["redis"]
        try:
            await call_with_timeout(
                lambda: r.set("doc:" + body.id, pack(vec), ex=DOC_TTL_S), settings.redis_timeout_s
            )
        except REDIS_ERRORS:
            return JSONResponse({"indexed": False}, status_code=503)
        return JSONResponse({"indexed": True})

    if provider is not None:
        instrument_fastapi(app, provider)

    admin = FastAPI(title="retriever admin", openapi_url=None)

    @admin.post("/admin/reload")
    async def reload() -> JSONResponse:
        try:
            state.load()
        except (OSError, IndexFileError) as exc:
            return JSONResponse(
                {"reloaded": False, "error": str(exc), "index_sha256": state.index_sha256},
                status_code=500,
            )
        return JSONResponse({"reloaded": True, "index_sha256": state.index_sha256})

    @admin.get("/admin/config")
    async def config() -> dict:
        return {
            "index_path": str(state.path),
            "index_sha256": state.index_sha256,
            "version": state.index.version,
            "corpus_size": len(state.index.corpus),
            "embed_iterations": settings.embed_iterations,
        }

    return app, admin, state


def main() -> None:
    from blastradius.common.serve import run
    from blastradius.common.telemetry import setup_tracing

    settings = RetrieverSettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    app, admin, _ = create_apps(settings, provider=provider)
    run(app, settings.port, admin, settings.admin_port)


if __name__ == "__main__":
    main()
