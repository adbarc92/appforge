"""Socket.IO handlers with malformed payloads, and poller failure recovery.

Handlers are called directly; the engine client and process control are faked.
"""

import asyncio

import pytest

from backend import main
from backend.engine.run import RunHandle

DONE = {"run_id": "p1", "status": "done", "phases": [], "tasks": [], "budget": {}}


class FakeClient:
    """One scripted reply per connection; exceptions are raised."""

    def __init__(self, *replies, approval=True):
        self.replies = list(replies)
        self.approval = approval
        self.approvals = []

    def __call__(self, url):  # stands in for the EngineClient constructor
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_run(self, run_id):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def get_state(self, run_id, keys):
        return {}

    async def submit_approval(self, *args):
        self.approvals.append(args)
        return self.approval


@pytest.fixture
def web(monkeypatch):
    """Record emitted events and stopped runs; register one live project, p1."""
    events, stopped = [], []

    async def emit(event, payload, **_kw):
        events.append((event, payload))

    async def stop_run(handle):
        stopped.append(handle.run_id)

    monkeypatch.setattr(main.sio, "emit", emit)
    monkeypatch.setattr(main, "stop_run", stop_run)
    monkeypatch.setattr(main, "_POLL_INTERVAL", 0)
    ctx = {"handle": RunHandle("p1", "url"), "idea": "i", "prev": None, "state": {}}
    monkeypatch.setitem(main._runs, "p1", ctx)
    return events, stopped


@pytest.mark.parametrize(
    "data", [None, "text", [], 7, {}, {"idea": None}, {"idea": 7}, {"idea": "  "}]
)
async def test_start_project_with_unusable_idea_returns_an_error(monkeypatch, data):
    async def unexpected(*_args, **_kw):
        raise AssertionError("no run may be started")

    monkeypatch.setattr(main, "start_run", unexpected)
    assert await main.start_project("sid", data) == {"error": "idea required"}


@pytest.mark.parametrize("handler", ["approve", "reject", "load_project"])
@pytest.mark.parametrize(
    "data", [None, "text", [], {}, {"project_id": None}, {"project_id": ["p1"]}]
)
async def test_handlers_with_unusable_project_id_return_an_error(handler, data):
    result = await getattr(main, handler)("sid", data)
    assert result == {"error": "project not found"}


async def test_stale_double_approval_is_reported(web, monkeypatch):
    client = FakeClient(approval=False)
    monkeypatch.setattr(main, "EngineClient", client)
    main._runs["p1"]["prev"] = {"phases": [{"name": "clarify", "gate": "pending"}]}
    result = await main.approve("sid", {"project_id": "p1"})
    assert result == {"error": "no pending gate"}
    assert client.approvals == [("p1", "clarify", "approved")]


async def test_reject_resolves_the_pending_gate(web, monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(main, "EngineClient", client)
    main._runs["p1"]["prev"] = {"phases": [{"name": "design", "gate": "pending"}]}
    assert await main.reject("sid", {"project_id": "p1"}) is None
    assert client.approvals == [("p1", "design", "rejected")]


async def test_poller_survives_transient_errors(web, monkeypatch):
    events, stopped = web
    blips = [ConnectionError("blip")] * (main._MAX_POLL_FAILURES - 1)
    running = {**DONE, "status": "running"}
    # The success in between must reset the consecutive-failure count.
    monkeypatch.setattr(
        main, "EngineClient", FakeClient(*blips, running, *blips, DONE)
    )
    await main._poll_and_emit("p1", "room")
    assert [p["status"] for e, p in events if e == "phase_complete"] == ["success"]
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_poller_releases_an_unreachable_run(web, monkeypatch):
    events, stopped = web
    down = [ConnectionError("down")] * main._MAX_POLL_FAILURES
    monkeypatch.setattr(main, "EngineClient", FakeClient(*down))
    await main._poll_and_emit("p1", "room")
    assert [p["status"] for e, p in events if e == "phase_complete"] == ["failed"]
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_unreachable_run_is_stopped_even_if_the_emit_fails(web, monkeypatch):
    _events, stopped = web
    attempted = []

    async def broken_emit(event, payload, **_kw):
        attempted.append(event)
        raise RuntimeError("socket gone")

    monkeypatch.setattr(main.sio, "emit", broken_emit)
    down = [ConnectionError("down")] * main._MAX_POLL_FAILURES
    monkeypatch.setattr(main, "EngineClient", FakeClient(*down))
    await main._poll_and_emit("p1", "room")
    assert attempted == ["phase_complete"]
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_unreachable_run_is_stopped_even_if_the_emit_is_cancelled(
    web, monkeypatch
):
    _events, stopped = web

    async def cancelled_emit(event, payload, **_kw):
        raise asyncio.CancelledError

    monkeypatch.setattr(main.sio, "emit", cancelled_emit)
    with pytest.raises(asyncio.CancelledError):
        await main._abandon_run("p1", "room", main._runs["p1"]["handle"])
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_unreachable_run_is_forgotten_even_if_teardown_fails(web, monkeypatch):
    async def broken_stop(handle):
        raise OSError("server task crashed")

    monkeypatch.setattr(main, "stop_run", broken_stop)
    await main._abandon_run("p1", "room", main._runs["p1"]["handle"])
    assert "p1" not in main._runs
