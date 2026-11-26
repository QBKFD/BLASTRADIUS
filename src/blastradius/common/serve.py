"""Run a service app and its admin app in one process on two ports (D-068)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import uvicorn


class _NoSignalServer(uvicorn.Server):
    """Admin server: leaves signal handling to the main server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _config(app: Any, port: int, lifespan: str) -> uvicorn.Config:
    # 0.0.0.0 inside the container; compose publishes ports on 127.0.0.1 only.
    return uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        workers=1,
        lifespan=lifespan,
        log_level="warning",
        access_log=False,
    )


async def serve(app: Any, port: int, admin_app: Any | None = None, admin_port: int = 0) -> None:
    main = uvicorn.Server(_config(app, port, "on"))
    if admin_app is None:
        await main.serve()
        return
    admin = _NoSignalServer(_config(admin_app, admin_port, "off"))
    admin_task = asyncio.create_task(admin.serve())
    try:
        await main.serve()
    finally:
        admin.should_exit = True
        await admin_task


def run(app: Any, port: int, admin_app: Any | None = None, admin_port: int = 0) -> None:
    asyncio.run(serve(app, port, admin_app, admin_port))
