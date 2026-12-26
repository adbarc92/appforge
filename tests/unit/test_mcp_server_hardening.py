"""State-server entrypoint, tool contract, malformed values and output ordering.

Tools are called in-process against a temporary database; nothing is served.
"""

import json
import runpy
import sqlite3
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from backend.engine import run as run_module
from backend.engine import state_server
from backend.engine.phases import PhasesConfig
from backend.engine.state_server import base_models_from_config, build_server
from backend.engine.store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
CFG = PhasesConfig.load(str(REPO_ROOT / "config" / "phases.yaml"))
NON_FINITE = ["NaN", "Infinity", "-Infinity", "1e999", '{"a": [NaN]}']


class _ToolBox:
    """Stands in for FastMCP: just collects the decorated tool functions."""

    def __init__(self):
        self.tools = {}

    def tool(self):
        def register(fn):
            self.tools[fn.__name__] = fn
            return fn

        return register


@pytest.fixture
async def call(tmp_path):
    """Call a tool by name and decode its reply as strict JSON."""
    store = Store(str(tmp_path / "run.db"), CFG, {})
    await store.connect()
    box = _ToolBox()
    state_server.register_tools(box, store)

    def reject(constant):
        raise AssertionError(f"{constant} is not JSON")

    async def _call(name, *args):
        return json.loads(await box.tools[name](*args), parse_constant=reject)

    yield _call
    await store.close()


@pytest.fixture
async def run_id(call):
    return (await call("create_run", "idea"))["run_id"]


async def _complete_available(call, run_id):
    """Complete everything claimable; returns the agent ids in claim order."""
    agents = []
    while (claim := await call("claim_next_task", run_id, "w1")) is not None:
        args = (claim["task_id"], "w1", claim["version"], "{}")
        assert await call("complete_task", *args) == {"ok": True}
        agents.append(claim["agent_id"])
    return agents


# --- command line ------------------------------------------------------------


@pytest.fixture
def served(monkeypatch):
    calls = []

    async def serve(*args):
        calls.append(args)

    monkeypatch.setattr(state_server, "serve", serve)
    return calls


def test_defaults_are_unchanged(served):
    state_server.main([])
    assert served == [("data/engine.db", "127.0.0.1", 8800)]


def test_root_script_forwards_its_arguments(served, monkeypatch):
    script = str(REPO_ROOT / "appforge_mcp_server.py")
    argv = [script, "--db", "x.db", "--host", "localhost", "--port", "9001"]
    monkeypatch.setattr("sys.argv", argv)
    runpy.run_path(script, run_name="__main__")
    assert served == [("x.db", "localhost", 9001)]


def test_importing_the_root_script_does_not_serve(served):
    runpy.run_path(str(REPO_ROOT / "appforge_mcp_server.py"), run_name="imported")
    assert served == []


@pytest.mark.parametrize("port", ["0", "-1", "65536", "http", "80.5", ""])
def test_unusable_port_is_a_usage_error(served, capsys, port):
    with pytest.raises(SystemExit) as exc:
        state_server.main([f"--port={port}"])
    assert exc.value.code == 2
    assert "must be 1-65535" in capsys.readouterr().err
    assert served == []


@pytest.mark.parametrize("port", ["1", "65535"])
def test_port_range_is_inclusive(served, port):
    state_server.main(["--port", port])
    assert served[0][2] == int(port)


@pytest.mark.parametrize("db", ["", "  "])
def test_blank_db_path_is_a_usage_error(served, capsys, db):
    """SQLite opens "" as a temporary database, silently losing the run."""
    with pytest.raises(SystemExit) as exc:
        state_server.main([f"--db={db}"])
    assert exc.value.code == 2
    assert "must not be blank" in capsys.readouterr().err
    assert served == []


# --- tool contract -----------------------------------------------------------


async def test_tool_names_and_required_arguments_are_stable(tmp_path):
    mcp, _store = build_server(str(tmp_path / "run.db"), CFG, {})
    required = {t.name: set(t.inputSchema["required"]) for t in await mcp.list_tools()}
    assert required == {
        "create_run": {"idea"},
        "get_state": {"run_id"},
        "put_state": {"run_id", "key", "value_json", "expected_version"},
        "claim_next_task": {"run_id", "worker_id"},
        "complete_task": {"task_id", "worker_id", "version", "result_json"},
        "heartbeat": {"task_id", "worker_id"},
        "fail_task": {"task_id", "worker_id", "version", "error"},
        "submit_approval": {"run_id", "phase", "decision"},
        "get_run": {"run_id"},
    }


async def test_bad_value_reaches_the_client_as_a_tool_error(tmp_path):
    mcp, store = build_server(str(tmp_path / "run.db"), CFG, {})
    await store.connect()
    try:
        with pytest.raises(ToolError, match="budget_limit must be finite"):
            await mcp.call_tool("create_run", {"idea": "i", "budget_limit": -1})
    finally:
        await store.close()


# --- malformed values --------------------------------------------------------


@pytest.mark.parametrize("limit", [float("nan"), float("inf"), float("-inf"), -0.01])
async def test_unusable_budget_limit_is_rejected(call, limit):
    with pytest.raises(ValueError, match="budget_limit must be finite and >= 0"):
        await call("create_run", "idea", limit)


async def test_zero_budget_is_still_allowed(call):
    run_id = (await call("create_run", "idea", 0.0))["run_id"]
    assert (await call("get_run", run_id))["budget"] == {"spent": 0, "limit": 0.0}


async def test_start_run_rejects_a_bad_budget_before_booting(monkeypatch):
    def unexpected(*_args, **_kw):
        raise AssertionError("no server may be started")

    monkeypatch.setattr(run_module, "serve", unexpected)
    with pytest.raises(ValueError, match="budget_limit"):
        await run_module.start_run("idea", budget_limit=-5.0)


@pytest.mark.parametrize("value", NON_FINITE)
async def test_put_state_rejects_non_finite_numbers(call, run_id, value):
    with pytest.raises(ValueError, match="value_json must not contain NaN"):
        await call("put_state", run_id, "prd", value, 0)
    assert await call("get_state", run_id) == {}


@pytest.mark.parametrize(
    ("result", "writes", "name"),
    [
        ("NaN", "null", "result_json"),
        ("{}", '{"prd": Infinity}', "state_writes_json"),
    ],
)
async def test_complete_task_rejects_non_finite_numbers(
    call, run_id, result, writes, name
):
    claim = await call("claim_next_task", run_id, "w1")
    args = (claim["task_id"], "w1", claim["version"])
    with pytest.raises(ValueError, match=f"{name} must not contain NaN"):
        await call("complete_task", *args, result, writes)
    # Nothing was written, and the claim is still good.
    assert await call("get_state", run_id) == {}
    assert await call("complete_task", *args, "{}") == {"ok": True}


@pytest.mark.parametrize(
    "value", [None, True, 0, -1.5, 1e308, "NaN", "\ud800", "é\n\0", [], {"a": [{}]}]
)
async def test_every_finite_json_value_round_trips(call, run_id, value):
    assert await call("put_state", run_id, "k", json.dumps(value), 0) == {"ok": True}
    expected = {"k": {"value": value, "version": 1}}
    assert await call("get_state", run_id) == expected


@pytest.mark.parametrize("key", ["../../etc/passwd", "'; DROP TABLE state; --", ""])
async def test_state_keys_are_opaque_data(call, run_id, key):
    await call("put_state", run_id, key, "1", 0)
    keys = json.dumps([key])
    expected = {key: {"value": 1, "version": 1}}
    assert await call("get_state", run_id, keys) == expected
    assert await call("get_state", "other-run", keys) == {}


# --- output ordering ---------------------------------------------------------


async def test_run_is_reported_and_executed_in_pipeline_order(call, run_id):
    claimed = await _complete_available(call, run_id)
    for gate in ("clarify", "design"):
        assert await call("submit_approval", run_id, gate, "approved") == {"ok": True}
        claimed += await _complete_available(call, run_id)

    run = await call("get_run", run_id)
    assert run["status"] == "done"
    assert [p["name"] for p in run["phases"]] == CFG.phase_names
    assert [t["agent_id"] for t in run["tasks"]] == CFG.all_agent_ids()
    assert claimed == CFG.all_agent_ids()


async def test_tasks_keep_their_place_as_their_status_changes(call, run_id):
    await _complete_available(call, run_id)
    await call("submit_approval", run_id, "clarify", "approved")

    async def order():
        return [t["agent_id"] for t in (await call("get_run", run_id))["tasks"]]

    before = await order()
    assert before == ["clarifying_pm", *CFG.agents_of("design")]
    claim = await call("claim_next_task", run_id, "w1")  # done, claimed, ready
    assert await order() == before
    await call("fail_task", claim["task_id"], "w1", claim["version"], "boom")
    assert await order() == before


async def test_state_is_ordered_by_key(call, run_id):
    for key in ("tasks", "adr", "prd"):
        await call("put_state", run_id, key, "1", 0)
    assert list(await call("get_state", run_id)) == ["adr", "prd", "tasks"]
    assert list(await call("get_state", run_id, '["tasks", "adr"]')) == ["adr", "tasks"]


# --- startup failures --------------------------------------------------------


async def test_failed_connect_closes_the_connection(tmp_path):
    """A leaked aiosqlite connection owns a thread that blocks process exit."""
    path = tmp_path / "notes.txt"
    path.write_bytes(b"not a database " * 400)
    store = Store(str(path), CFG, {})
    with pytest.raises(sqlite3.DatabaseError):
        await store.connect()
    assert store._db is None


def _agents_yaml(tmp_path, text):
    path = tmp_path / "agents.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("text", ["", "agents:\n", "agents: {}\n", "eco_mode: {}\n"])
def test_config_without_agents_has_no_base_models(tmp_path, text):
    assert base_models_from_config(_agents_yaml(tmp_path, text)) == {}


@pytest.mark.parametrize("agent", ["", " {}", " { llm: }", " { llm: { model: } }"])
def test_agent_without_a_model_maps_to_none(tmp_path, agent):
    path = _agents_yaml(tmp_path, f"agents:\n  a:{agent}\n")
    assert base_models_from_config(path) == {"a": None}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- a\n", "must be a mapping"),
        ("agents: [a]\n", "agents must be a mapping"),
        ("agents: { a: gpt-4o }\n", "a must be a mapping"),
        ("agents: { a: { llm: gpt-4o } }\n", "a.llm must be a mapping"),
        ("agents: { a: { llm: { model: 4.1 } } }\n", "a.llm.model must be a string"),
    ],
)
def test_malformed_agents_config_is_rejected(tmp_path, text, message):
    with pytest.raises(ValueError, match=message):
        base_models_from_config(_agents_yaml(tmp_path, text))
