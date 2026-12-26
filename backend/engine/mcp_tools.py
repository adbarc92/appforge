"""MCP tool definitions for the AppForge state server. JSON string in/out."""

from __future__ import annotations

import json
import uuid
from typing import Any

from backend.engine.store import Store


def _parse_json(text: str, name: str) -> Any:
    """json.loads, minus the non-finite numbers JSON itself does not have.

    Python reads NaN and Infinity (and overflows 1e999 to inf), then writes them
    back out as bare NaN/Infinity, which a browser's JSON.parse rejects.
    """
    value = json.loads(text)
    try:
        json.dumps(value, allow_nan=False)
    except ValueError as exc:
        raise ValueError(f"{name} must not contain NaN or Infinity") from exc
    return value


def _parse_keys(keys_json: str) -> list[str] | None:
    keys = json.loads(keys_json)
    if keys is None:
        return None
    # A JSON string would otherwise be queried one character at a time.
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise ValueError("keys_json must be null or a JSON array of strings")
    return keys


def _parse_state_writes(state_writes_json: str) -> dict | None:
    writes = _parse_json(state_writes_json, "state_writes_json")
    # Falsy non-objects ([], "", 0) would otherwise complete with writes dropped.
    if writes is not None and not isinstance(writes, dict):
        raise ValueError("state_writes_json must be null or a JSON object")
    return writes


def register_tools(mcp, store: Store) -> None:
    @mcp.tool()
    async def create_run(idea: str, budget_limit: float = 200.0) -> str:
        run_id = uuid.uuid4().hex
        await store.create_run(run_id, idea, budget_limit)
        return json.dumps({"run_id": run_id})

    @mcp.tool()
    async def get_state(run_id: str, keys_json: str = "null") -> str:
        state = await store.get_state(run_id, _parse_keys(keys_json))
        return json.dumps(
            {k: {"value": v[0], "version": v[1]} for k, v in state.items()}
        )

    @mcp.tool()
    async def put_state(
        run_id: str, key: str, value_json: str, expected_version: int
    ) -> str:
        ok = await store.put_state(
            run_id, key, _parse_json(value_json, "value_json"), expected_version
        )
        return json.dumps({"ok": ok})

    @mcp.tool()
    async def claim_next_task(run_id: str, worker_id: str) -> str:
        cr = await store.claim_next_task(run_id, worker_id)
        return json.dumps(cr.model_dump() if cr is not None else None)

    @mcp.tool()
    async def complete_task(
        task_id: str,
        worker_id: str,
        version: int,
        result_json: str,
        state_writes_json: str = "null",
    ) -> str:
        ok = await store.complete_task(
            task_id,
            worker_id,
            version,
            _parse_json(result_json, "result_json"),
            _parse_state_writes(state_writes_json),
        )
        return json.dumps({"ok": ok})

    @mcp.tool()
    async def heartbeat(task_id: str, worker_id: str) -> str:
        return json.dumps({"ok": await store.heartbeat(task_id, worker_id)})

    @mcp.tool()
    async def fail_task(task_id: str, worker_id: str, version: int, error: str) -> str:
        await store.fail_task(task_id, worker_id, version, error)
        return json.dumps({"ok": True})

    @mcp.tool()
    async def submit_approval(run_id: str, phase: str, decision: str) -> str:
        ok = await store.submit_approval(run_id, phase, decision)
        return json.dumps({"ok": ok})

    @mcp.tool()
    async def get_run(run_id: str) -> str:
        return json.dumps(await store.snapshot(run_id))
