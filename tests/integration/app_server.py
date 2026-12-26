"""Test helper: serve an ASGI app from the test's own event loop."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import uvicorn

from backend.engine.state_server import free_port


async def _serve(server: uvicorn.Server) -> None:
    # uvicorn reports a failed bind with sys.exit(1). A SystemExit inside a task
    # tears down the whole event loop instead of being stored on the task.
    try:
        await server.serve()
    except SystemExit as exc:
        raise RuntimeError(
            f"server failed to start on port {server.config.port}"
        ) from exc


@asynccontextmanager
async def running_app(app, port: int | None = None):
    """Yield ``(server, url)`` once the app accepts connections; stop it on exit."""
    port = port or free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    task = asyncio.create_task(_serve(server))
    try:
        while not server.started:
            if task.done():
                await task  # raises whatever stopped the server
                raise RuntimeError("server exited before it started")
            await asyncio.sleep(0.02)
        yield server, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
