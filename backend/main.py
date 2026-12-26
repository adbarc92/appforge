"""FastAPI + Socket.IO bridge over the parallel MCP orchestration engine.

Run: uv run -- python -m backend.main   (serves on :8000)
The React frontend's existing Socket.IO events are driven by live engine runs.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import socketio
import structlog
from fastapi import FastAPI

from backend.engine import webbridge
from backend.engine.client import EngineClient
from backend.engine.run import RunHandle, start_run, stop_run
from backend.engine.state_server import base_models_from_config

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def _lifespan(_app):
    yield
    await shutdown()


app = FastAPI(title="AppForge engine backend", version="1.0.0", lifespan=_lifespan)
sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
)
asgi_app = socketio.ASGIApp(sio, other_asgi_app=app, socketio_path="/socket.io")

_BASE_MODELS = base_models_from_config()
_runs: dict[str, dict[str, Any]] = {}  # project_id -> {handle, idea, poller, prev}
_POLL_INTERVAL = 0.4
_MAX_POLL_FAILURES = 5  # consecutive


def _text_field(data: Any, key: str) -> str:
    """A stripped string field from an untrusted Socket.IO payload, else ''."""
    value = data.get(key) if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _run_db_path() -> str:
    """A distinct SQLite file for every run.

    Each start_run boots its own state-server PROCESS, and the store's
    single-writer guarantee is an in-process asyncio.Lock — it serialises
    nothing across processes. Pointing two live runs at one file therefore puts
    two OS writers on it, which surfaces as "database is locked" out of
    claim_next_task and gets laundered into task retries that can fail the run.
    APPFORGE_WEB_DB names the base path; each run takes a unique sibling of it.
    """
    base = Path(os.getenv("APPFORGE_WEB_DB", "data/web.db"))
    return str(base.with_name(f"{base.stem}-{uuid4().hex}{base.suffix}"))


async def _emit_safely(project_id: str, room: str, event: str, payload: dict) -> None:
    """Emit to a project's room; a failed delivery must not end its run.

    A client that missed an event catches up through load_project.
    """
    try:
        await sio.emit(event, payload, room=room)
    except Exception as e:  # noqa: BLE001 - reporting is best effort
        logger.warning(
            "web.emit_error", project_id=project_id, emitted=event, error=str(e)
        )


async def _stop_safely(project_id: str, handle: RunHandle) -> None:
    try:
        await stop_run(handle)
    except Exception as e:  # noqa: BLE001 - the server task may have crashed
        logger.warning("web.teardown_error", project_id=project_id, error=str(e))


async def _release_run(project_id: str, handle: RunHandle) -> None:
    """Stop a run's processes, then forget it. No-op if already released."""
    if project_id not in _runs:
        return
    # Only forget the run after teardown finishes; if cancelled mid-teardown,
    # keep it registered so shutdown() can still stop its processes.
    await _stop_safely(project_id, handle)
    _runs.pop(project_id, None)


async def _abandon_run(project_id: str, room: str, handle: RunHandle) -> None:
    """Report an unreachable run as failed and release its processes."""
    try:
        await _emit_safely(
            project_id,
            room,
            "phase_complete",
            {"phase": 10, "summary": "run failed", "status": "failed"},
        )
    finally:
        await _release_run(project_id, handle)


async def _poll_and_emit(project_id: str, room: str) -> None:
    """Relay a run's progress until it ends, then release its processes.

    The poller is the run's only owner, so every way out of it, including
    cancellation, must go through _release_run.
    """
    ctx = _runs[project_id]
    handle: RunHandle = ctx["handle"]
    prev = None
    failures = 0
    try:
        while True:
            try:
                async with EngineClient(handle.url) as c:
                    snap = await c.get_run(handle.run_id)
                    keys = ["prd", "adr", "tasks", "design_spec"]
                    state = {
                        k: v["value"]
                        for k, v in (await c.get_state(handle.run_id, keys)).items()
                    }
            except Exception as e:  # noqa: BLE001 - transient, or the server is gone
                failures += 1
                logger.warning(
                    "web.poller_error",
                    project_id=project_id,
                    error=str(e),
                    failures=failures,
                )
                if failures >= _MAX_POLL_FAILURES:
                    await _abandon_run(project_id, room, handle)
                    return
                await asyncio.sleep(_POLL_INTERVAL)
                continue
            failures = 0
            events = webbridge.diff_to_events(prev, snap, state, _BASE_MODELS)
            for event, payload in events:
                await _emit_safely(project_id, room, event, payload)
            prev = snap
            ctx["prev"], ctx["state"] = snap, state
            # "unknown": the server has no such run, and never will.
            if snap["status"] in ("done", "failed", "unknown"):
                await _emit_safely(
                    project_id,
                    room,
                    "phase_complete",
                    {
                        "phase": 10,
                        "summary": f"run {snap['status']}",
                        "status": "success" if snap["status"] == "done" else "failed",
                    },
                )
                return
            await asyncio.sleep(_POLL_INTERVAL)
    except Exception as e:  # noqa: BLE001 - don't leave the client at "running"
        logger.warning("web.poller_crashed", project_id=project_id, error=str(e))
        await _abandon_run(project_id, room, handle)
    finally:
        await _release_run(project_id, handle)


@sio.event
async def connect(sid, environ, auth=None):  # noqa: ARG001
    pass


@sio.event
async def start_project(sid, data):
    idea = _text_field(data, "idea")
    if not idea:
        return {"error": "idea required"}
    handle = await start_run(
        idea,
        workers=4,
        budget_limit=200.0,
        db_path=_run_db_path(),
    )
    project_id = handle.run_id
    room = f"project:{project_id}"
    _runs[project_id] = {"handle": handle, "idea": idea, "prev": None, "state": {}}
    try:
        await sio.enter_room(sid, room)  # raises if the client left during boot
        await sio.emit("project_created", {"project_id": project_id}, to=sid)
        _runs[project_id]["poller"] = asyncio.create_task(
            _poll_and_emit(project_id, room)
        )
    except BaseException:
        # Nobody learned the project id and no poller owns the run.
        await _release_run(project_id, handle)
        raise
    return None


async def _resolve_gate(project_id: str, decision: str) -> dict | None:
    ctx = _runs.get(project_id)
    if not ctx:
        return {"error": "project not found"}
    snap = ctx.get("prev") or {}
    pending = next((p for p in snap.get("phases", []) if p["gate"] == "pending"), None)
    if pending is None:
        return {"error": "no pending gate"}
    async with EngineClient(ctx["handle"].url) as c:
        # `prev` can be one poll stale, so the store has the final say.
        if not await c.submit_approval(project_id, pending["name"], decision):
            return {"error": "no pending gate"}
    return None


@sio.event
async def approve(sid, data):  # noqa: ARG001
    return await _resolve_gate(_text_field(data, "project_id"), "approved")


@sio.event
async def reject(sid, data):  # noqa: ARG001
    return await _resolve_gate(_text_field(data, "project_id"), "rejected")


@sio.event
async def load_project(sid, data):
    project_id = _text_field(data, "project_id")
    ctx = _runs.get(project_id)
    if not ctx:
        return {"error": "project not found"}
    await sio.enter_room(sid, f"project:{project_id}")
    ps = webbridge.to_project_state(
        ctx.get("prev")
        or {
            "run_id": project_id,
            "status": "running",
            "phases": [],
            "tasks": [],
            "budget": {},
        },
        ctx["idea"],
        ctx.get("state", {}),
    )
    await sio.emit("project_state", ps, to=sid)
    return None


@sio.event
async def disconnect(sid):  # noqa: ARG001
    pass


async def shutdown() -> None:
    for project_id, ctx in list(_runs.items()):
        poller = ctx.get("poller")
        if poller:
            poller.cancel()
            # One run's crashed poller must not keep the others from stopping.
            await asyncio.gather(poller, return_exceptions=True)
        # Not redundant with the poller's own teardown: the cancel may have
        # interrupted that, or arrived before the poller first ran. stop_run is
        # safe to repeat.
        await _stop_safely(project_id, ctx["handle"])
    _runs.clear()


def main() -> None:
    import uvicorn

    uvicorn.run("backend.main:asgi_app", host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
