"""Standalone FastMCP state server wrapping the single-writer Store."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import socket
from pathlib import Path

import yaml
from mcp.server.fastmcp import FastMCP

from backend.engine.mcp_tools import register_tools
from backend.engine.phases import PhasesConfig, as_mapping, load_downgrade_paths
from backend.engine.store import Store


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def base_models_from_config(path: str = "config/agents.yaml") -> dict[str, str]:
    raw = as_mapping(yaml.safe_load(Path(path).read_text(encoding="utf-8")), path)
    models = {}
    for aid, agent in as_mapping(raw.get("agents"), f"{path} agents").items():
        where = f"{path} {aid}"
        llm = as_mapping(as_mapping(agent, where).get("llm"), f"{where}.llm")
        model = llm.get("model")
        # An unquoted `model: 4.1` is a float, which every claim would choke on.
        if model is not None and not isinstance(model, str):
            raise ValueError(f"{where}.llm.model must be a string, got {model!r}")
        models[aid] = model
    return models


def build_server(db_path, cfg=None, base_models=None, lease_s: float = 120.0):
    cfg = cfg or PhasesConfig.load()
    base_models = base_models if base_models is not None else base_models_from_config()
    store = Store(
        db_path,
        cfg,
        base_models,
        lease_s=lease_s,
        downgrade_paths=load_downgrade_paths(),
    )
    mcp = FastMCP("appforge-state", stateless_http=True)
    register_tools(mcp, store)
    return mcp, store


async def _reaper_loop(store: Store, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        with contextlib.suppress(Exception):  # reaper must never crash the server
            await store.reap_expired()


async def serve(
    db_path,
    host="127.0.0.1",
    port=8800,
    cfg=None,
    base_models=None,
    lease_s: float = 120.0,
    reaper_interval: float = 30.0,
) -> None:
    import uvicorn

    mcp, store = build_server(db_path, cfg, base_models, lease_s)
    await store.connect()
    reaper = asyncio.create_task(_reaper_loop(store, reaper_interval))
    app = mcp.streamable_http_app()
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="error")
    )
    try:
        await server.serve()
    finally:
        reaper.cancel()
        await asyncio.gather(reaper, return_exceptions=True)
        await store.close()


def _db_arg(value: str) -> str:
    # SQLite opens "" as a temporary database and deletes it on close.
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be blank")
    return value


def _port_arg(value: str) -> int:
    # 0 would bind a random port that is never reported to anyone.
    if not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise argparse.ArgumentTypeError(f"must be 1-65535, got {value!r}")
    return int(value)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--db", type=_db_arg, default="data/engine.db")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=_port_arg, default=8800)
    a = p.parse_args(argv)
    asyncio.run(serve(a.db, a.host, a.port))


if __name__ == "__main__":
    main()
