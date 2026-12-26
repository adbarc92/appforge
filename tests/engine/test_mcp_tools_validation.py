"""MCP tool argument validation, called directly without a server."""

import json

import pytest

from backend.engine.mcp_tools import register_tools
from backend.engine.phases import PhasesConfig
from backend.engine.store import Store

CFG = PhasesConfig.load("config/phases.yaml")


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
async def tools(tmp_path):
    store = Store(str(tmp_path / "run.db"), CFG, {})
    await store.connect()
    box = _ToolBox()
    register_tools(box, store)
    yield box.tools
    await store.close()


@pytest.fixture
async def run_id(tools):
    return json.loads(await tools["create_run"]("idea"))["run_id"]


async def _claim(tools, run_id):
    return json.loads(await tools["claim_next_task"](run_id, "w1"))


@pytest.mark.parametrize("keys", ['"prd"', "{}", "1", "[1]", "[null]", "false"])
async def test_get_state_rejects_keys_that_are_not_a_string_list(tools, run_id, keys):
    with pytest.raises(ValueError, match="keys_json"):
        await tools["get_state"](run_id, keys)


async def test_get_state_key_selection(tools, run_id):
    await tools["put_state"](run_id, "prd", '"PRD"', 0)
    expected = {"prd": {"value": "PRD", "version": 1}}
    assert json.loads(await tools["get_state"](run_id)) == expected
    assert json.loads(await tools["get_state"](run_id, '["prd"]')) == expected
    assert json.loads(await tools["get_state"](run_id, "[]")) == {}


@pytest.mark.parametrize("writes", ["[]", '""', "0", "false", '["prd"]', '"prd"'])
async def test_complete_task_rejects_non_object_state_writes(tools, run_id, writes):
    claim = await _claim(tools, run_id)
    with pytest.raises(ValueError, match="state_writes_json"):
        await tools["complete_task"](
            claim["task_id"], "w1", claim["version"], "{}", writes
        )
    run = json.loads(await tools["get_run"](run_id))
    assert run["tasks"][0]["status"] == "claimed"  # still retryable


async def test_malformed_json_argument_changes_nothing(tools, run_id):
    with pytest.raises(json.JSONDecodeError):
        await tools["put_state"](run_id, "prd", "{not json", 0)
    assert json.loads(await tools["get_state"](run_id)) == {}


async def test_submit_approval_reports_whether_the_gate_was_resolved(tools, run_id):
    approve = tools["submit_approval"]
    assert json.loads(await approve(run_id, "clarify", "approved")) == {"ok": False}

    claim = await _claim(tools, run_id)
    await tools["complete_task"](claim["task_id"], "w1", claim["version"], "{}")

    assert json.loads(await approve(run_id, "clarify", "approved")) == {"ok": True}
    assert json.loads(await approve(run_id, "clarify", "approved")) == {"ok": False}


async def test_claim_for_unknown_run_returns_null(tools):
    assert await _claim(tools, "ghost") is None
