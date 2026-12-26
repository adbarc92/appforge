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


# --- poller teardown when emission fails or is cancelled ----------------------

# Its first poll emits agent_status, then budget_update.
RUNNING = {
    **DONE,
    "status": "running",
    "tasks": [{"agent_id": "a", "status": "claimed", "owner": "w0", "model": None}],
    "budget": {"spent": 1.0, "limit": 5.0},
}


def _failing_emit(events, fail_on, error):
    async def emit(event, payload, **_kw):
        events.append((event, payload))
        if event == fail_on:
            raise error

    return emit


@pytest.mark.parametrize("fail_on", ["agent_status", "budget_update"])
async def test_failed_progress_emit_does_not_end_the_run(web, monkeypatch, fail_on):
    events, stopped = web
    emit = _failing_emit(events, fail_on, RuntimeError("socket gone"))
    monkeypatch.setattr(main.sio, "emit", emit)
    client = FakeClient(RUNNING, {**RUNNING, "status": "done"})
    monkeypatch.setattr(main, "EngineClient", client)
    await main._poll_and_emit("p1", "room")
    # The event after the failed one still goes out, and nothing is re-sent.
    names = [e for e, _ in events]
    assert names == ["agent_status", "budget_update", "phase_complete"]
    assert events[-1][1]["status"] == "success"
    assert client.replies == []
    assert stopped == ["p1"]
    assert "p1" not in main._runs


@pytest.mark.parametrize("status", ["done", "failed"])
async def test_finished_run_is_stopped_even_if_the_final_emit_fails(
    web, monkeypatch, status
):
    events, stopped = web
    emit = _failing_emit(events, "phase_complete", RuntimeError("socket gone"))
    monkeypatch.setattr(main.sio, "emit", emit)
    monkeypatch.setattr(main, "EngineClient", FakeClient({**DONE, "status": status}))
    await main._poll_and_emit("p1", "room")
    assert [e for e, _ in events] == ["phase_complete"]
    assert stopped == ["p1"]
    assert "p1" not in main._runs


@pytest.mark.parametrize(
    ("snapshot", "event"), [(RUNNING, "agent_status"), (DONE, "phase_complete")]
)
async def test_run_is_stopped_if_an_emit_raises_cancelled(
    web, monkeypatch, snapshot, event
):
    events, stopped = web
    emit = _failing_emit(events, event, asyncio.CancelledError())
    monkeypatch.setattr(main.sio, "emit", emit)
    monkeypatch.setattr(main, "EngineClient", FakeClient(snapshot))
    with pytest.raises(asyncio.CancelledError):
        await main._poll_and_emit("p1", "room")
    assert [e for e, _ in events] == [event]
    assert stopped == ["p1"]
    assert "p1" not in main._runs


@pytest.mark.parametrize("snapshot", [RUNNING, DONE])
async def test_run_is_stopped_if_the_poller_is_cancelled_mid_emit(
    web, monkeypatch, snapshot
):
    _events, stopped = web
    emitting = asyncio.Event()

    async def blocked_emit(event, payload, **_kw):
        emitting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main.sio, "emit", blocked_emit)
    monkeypatch.setattr(main, "EngineClient", FakeClient(snapshot))
    poller = asyncio.create_task(main._poll_and_emit("p1", "room"))
    await asyncio.wait_for(emitting.wait(), timeout=5)
    poller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poller
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_run_is_stopped_if_the_poller_is_cancelled_between_polls(
    web, monkeypatch
):
    _events, stopped = web
    emitted = asyncio.Event()

    async def emit(event, payload, **_kw):
        if event == "budget_update":  # the last event of the poll
            emitted.set()

    monkeypatch.setattr(main.sio, "emit", emit)
    monkeypatch.setattr(main, "_POLL_INTERVAL", 3600)
    monkeypatch.setattr(main, "EngineClient", FakeClient(RUNNING))
    poller = asyncio.create_task(main._poll_and_emit("p1", "room"))
    await asyncio.wait_for(emitted.wait(), timeout=5)
    poller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poller
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_finished_run_is_forgotten_even_if_teardown_fails(web, monkeypatch):
    async def broken_stop(handle):
        raise OSError("server task crashed")

    monkeypatch.setattr(main, "stop_run", broken_stop)
    monkeypatch.setattr(main, "EngineClient", FakeClient(DONE))
    await main._poll_and_emit("p1", "room")
    assert "p1" not in main._runs


async def test_crashed_poller_reports_failure_and_stops_the_run_once(web, monkeypatch):
    events, stopped = web

    def broken_diff(*_args):
        raise KeyError("gate")

    monkeypatch.setattr(main.webbridge, "diff_to_events", broken_diff)
    monkeypatch.setattr(main, "EngineClient", FakeClient(RUNNING))
    await main._poll_and_emit("p1", "room")
    assert [(e, p["status"]) for e, p in events] == [("phase_complete", "failed")]
    assert stopped == ["p1"]
    assert "p1" not in main._runs


async def test_run_unknown_to_its_server_ends_as_failed(web, monkeypatch):
    events, stopped = web
    unknown = {**DONE, "status": "unknown"}
    monkeypatch.setattr(main, "EngineClient", FakeClient(unknown))
    await main._poll_and_emit("p1", "room")
    assert [(e, p["status"]) for e, p in events] == [("phase_complete", "failed")]
    assert stopped == ["p1"]


# --- start_project and shutdown ----------------------------------------------


@pytest.mark.parametrize("failing_call", ["enter_room", "emit"])
@pytest.mark.parametrize("error", [ValueError, asyncio.CancelledError])
async def test_run_is_stopped_if_its_client_cannot_be_told(
    web, monkeypatch, failing_call, error
):
    _events, stopped = web

    async def start_run(*_args, **_kw):
        return RunHandle("p2", "url")

    async def enter_room(*_args, **_kw):
        return None

    async def broken(*_args, **_kw):
        raise error("client left during boot")

    monkeypatch.setattr(main, "start_run", start_run)
    monkeypatch.setattr(main.sio, "enter_room", enter_room)
    monkeypatch.setattr(main.sio, failing_call, broken)
    with pytest.raises(error):
        await main.start_project("sid", {"idea": "todo app"})
    assert stopped == ["p2"]
    assert "p2" not in main._runs
    assert "p1" in main._runs  # other runs are left alone


async def test_shutdown_stops_every_run_despite_individual_failures(web, monkeypatch):
    _events, stopped = web

    async def crash():
        raise RuntimeError("poller crashed")

    async def stop_run(handle):
        stopped.append(handle.run_id)
        if handle.run_id == "p1":
            raise OSError("server task crashed")

    monkeypatch.setattr(main, "stop_run", stop_run)
    crashed = asyncio.create_task(crash())
    await asyncio.wait([crashed])
    runs = {
        "p1": {"handle": RunHandle("p1", "url"), "poller": crashed},
        "p2": {"handle": RunHandle("p2", "url")},  # not being polled yet
    }
    monkeypatch.setattr(main, "_runs", runs)
    await main.shutdown()
    assert stopped == ["p1", "p2"]
    assert main._runs == {}


async def test_shutdown_completes_a_teardown_it_interrupted(web, monkeypatch):
    _events, stopped = web
    stopping = asyncio.Event()

    async def stop_run(handle):
        if not stopping.is_set():
            stopping.set()
            await asyncio.Event().wait()  # until shutdown cancels the poller
        stopped.append(handle.run_id)

    monkeypatch.setattr(main, "stop_run", stop_run)
    monkeypatch.setattr(main, "EngineClient", FakeClient(DONE))
    monkeypatch.setattr(main, "_runs", {"p1": main._runs["p1"]})
    poller = asyncio.create_task(main._poll_and_emit("p1", "room"))
    main._runs["p1"]["poller"] = poller
    await asyncio.wait_for(stopping.wait(), timeout=5)
    await main.shutdown()
    assert poller.cancelled()
    assert stopped == ["p1"]
    assert main._runs == {}
