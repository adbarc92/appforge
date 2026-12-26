"""Worker loop and run-controller edge cases, with the MCP client faked out."""

import asyncio

import pytest

from backend.engine import run as run_module
from backend.engine import worker as worker_module
from backend.engine.phases import PhasesConfig
from backend.engine.run import RunHandle, stop_run

CFG = PhasesConfig.load("config/phases.yaml")
CLAIM = {
    "task_id": "r1:design:tech_lead",
    "agent_id": "tech_lead",
    "phase": "design",
    "input": {"prd": "PRD"},
    "model": "m",
    "version": 1,
}


class FakeClient:
    def __init__(self, claims=(), status="done"):
        self.claims = list(claims)
        self.status = status
        self.completed = []
        self.failed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def claim_next_task(self, run_id, worker_id):
        return self.claims.pop(0) if self.claims else None

    async def get_run(self, run_id):
        return {"status": self.status, "phases": []}

    async def heartbeat(self, task_id, worker_id):
        return True

    async def complete_task(self, *args):
        self.completed.append(args)
        return True

    async def fail_task(self, *args):
        self.failed.append(args)


class FakeRegistry:
    def __init__(self, result):
        self.result = result

    def get(self, agent_id):
        return self

    async def execute(self, task):
        return self.result


async def _run_worker(monkeypatch, client, result=None):
    monkeypatch.setattr(worker_module, "EngineClient", lambda url: client)
    return await asyncio.wait_for(
        worker_module.run_worker(
            "url", "r1", "w1", cfg=CFG, registry=FakeRegistry(result)
        ),
        timeout=5,
    )


async def test_worker_fails_the_task_when_the_agent_reports_an_error(monkeypatch):
    client = FakeClient([CLAIM])
    error = {"status": "error", "error": "invalid LLM response"}
    assert await _run_worker(monkeypatch, client, error) == 0
    assert client.completed == []
    assert client.failed == [
        (CLAIM["task_id"], "w1", 1, "tech_lead failed: invalid LLM response")
    ]


async def test_worker_completes_a_successful_task(monkeypatch):
    client = FakeClient([CLAIM])
    ok = {"status": "success", "artifact": {"tasks": []}}
    assert await _run_worker(monkeypatch, client, ok) == 1
    assert client.failed == []
    assert client.completed[0][-1] == {"tasks": []}


async def test_worker_exits_when_the_run_does_not_exist(monkeypatch):
    with pytest.raises(RuntimeError, match="'r1' does not exist"):
        await _run_worker(monkeypatch, FakeClient(status="unknown"))


async def test_drive_gates_returns_when_the_run_does_not_exist(monkeypatch):
    client = FakeClient(status="unknown")
    monkeypatch.setattr(run_module, "EngineClient", lambda url: client)
    snap = await asyncio.wait_for(
        run_module._drive_gates("url", "r1", True, timeout=60, poll=0.01), timeout=5
    )
    assert snap["status"] == "unknown"


async def test_heartbeat_survives_a_transient_error_and_stops_on_lost_lease():
    class Client:
        replies = [RuntimeError("connection reset"), True, False]
        calls = 0

        async def heartbeat(self, task_id, worker_id):
            reply = self.replies[self.calls]
            self.calls += 1
            if isinstance(reply, Exception):
                raise reply
            return reply

    client = Client()
    await asyncio.wait_for(
        worker_module._heartbeat_loop(client, "t", "w1", interval=0), timeout=5
    )
    assert client.calls == 3


class FakeProc:
    def __init__(self, already_gone=False, ignores_terminate=False):
        self.already_gone = already_gone
        self.ignores_terminate = ignores_terminate
        self.returncode = None
        self.killed = False

    def terminate(self):
        if self.already_gone:
            raise ProcessLookupError

    def kill(self):
        self.killed = True

    async def wait(self):
        if self.ignores_terminate and not self.killed:
            raise TimeoutError  # what wait_for raises after its 5s timeout
        self.returncode = 0
        return 0


async def _stop(*procs):
    server = asyncio.create_task(asyncio.sleep(3600))
    await asyncio.sleep(0)
    await stop_run(RunHandle("r1", "url", procs=list(procs), server_task=server))
    return server


async def test_stop_run_continues_past_a_worker_that_already_exited():
    gone, other = FakeProc(already_gone=True), FakeProc()
    server = await _stop(gone, other)
    assert server.cancelled()
    assert gone.returncode == 0 and other.returncode == 0


async def test_stop_run_reaps_a_worker_it_had_to_kill():
    stubborn = FakeProc(ignores_terminate=True)
    server = await _stop(stubborn)
    assert stubborn.killed and stubborn.returncode == 0
    assert server.cancelled()
