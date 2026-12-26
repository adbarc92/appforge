"""Store ordering and guards, non-finite JSON, and run-controller cleanup.

Everything runs in-process: the clock, state server, MCP client and worker
processes are all faked.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.engine import run as run_module
from backend.engine.mcp_tools import _parse_json, _parse_keys, register_tools
from backend.engine.phases import PhasesConfig
from backend.engine.run import RunHandle, run_pipeline, start_run, stop_run
from backend.engine.store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
CFG = PhasesConfig.load(str(REPO_ROOT / "config" / "phases.yaml"))
DESIGN = list(CFG.agents_of("design"))
LEASE_S = 100.0


@pytest.fixture
def clock():
    """The store's clock. It only moves when a test moves it, so timestamps tie."""
    return SimpleNamespace(now=1000.0)


@pytest.fixture
async def store(tmp_path, monkeypatch, clock):
    s = Store(
        str(tmp_path / "run.db"),
        CFG,
        dict.fromkeys(CFG.all_agent_ids(), "big"),
        lease_s=LEASE_S,
        downgrade_paths={"big": "small"},
    )
    monkeypatch.setattr(s, "_now", lambda: clock.now)
    await s.connect()
    await s.create_run("r1", "idea", 200.0)
    yield s
    await s.close()


async def _complete_available(store, run_id="r1"):
    """Complete everything claimable; returns the claims in order."""
    claims = []
    while (c := await store.claim_next_task(run_id, "w1")) is not None:
        assert await store.complete_task(c.task_id, "w1", c.version, {})
        claims.append(c)
    return claims


async def _open_design(store, run_id="r1"):
    await _complete_available(store, run_id)
    assert await store.submit_approval(run_id, "clarify", "approved")


async def _status(store, run_id="r1"):
    return (await store.snapshot(run_id))["status"]


# --- store: claim ordering ---------------------------------------------------


async def test_tied_timestamps_claim_in_config_order_within_each_run(store):
    await store.create_run("r2", "other", 200.0)
    await _open_design(store, "r2")
    await _open_design(store, "r1")
    for run_id in ("r1", "r2"):
        claims = await _complete_available(store, run_id)
        assert [(c.run_id, c.agent_id) for c in claims] == [
            (run_id, agent) for agent in DESIGN
        ]


async def test_older_task_is_claimed_before_an_earlier_row(store):
    await _open_design(store)
    await store._db.execute(
        "UPDATE tasks SET created_at=0 WHERE agent_id=?", (DESIGN[-1],)
    )
    await store._db.commit()
    claims = await _complete_available(store)
    assert [c.agent_id for c in claims] == [DESIGN[-1], *DESIGN[:-1]]


async def test_failed_task_is_retried_ahead_of_its_siblings(store):
    await _open_design(store)
    first = await store.claim_next_task("r1", "w1")
    await store.fail_task(first.task_id, "w1", first.version, "boom")
    retry = await store.claim_next_task("r1", "w2")
    assert retry.task_id == first.task_id
    assert retry.version > first.version


async def test_rejected_phase_reruns_in_the_same_order(store):
    await _open_design(store)
    before = [c.agent_id for c in await _complete_available(store)]
    assert await store.submit_approval("r1", "design", "rejected")
    assert [c.agent_id for c in await _complete_available(store)] == before == DESIGN


# --- store: leases -----------------------------------------------------------


async def test_lease_is_held_through_its_exact_expiry(store, clock):
    await store.claim_next_task("r1", "w1")
    clock.now += LEASE_S
    assert await store.reap_expired() == 0
    clock.now += 0.5
    assert await store.reap_expired() == 1


async def test_heartbeat_extends_the_lease_from_now(store, clock):
    c = await store.claim_next_task("r1", "w1")
    clock.now += LEASE_S - 1
    assert await store.heartbeat(c.task_id, "w1")
    clock.now += LEASE_S - 1
    assert await store.reap_expired() == 0


async def test_exhausted_leases_fail_only_their_own_run(store, clock):
    await store.create_run("r2", "other", 200.0)
    for _ in range(Store.MAX_ATTEMPTS):
        assert await store.claim_next_task("r1", "w1") is not None
        clock.now += LEASE_S + 1
        assert await store.reap_expired() == 1
    assert await _status(store, "r1") == "failed"
    assert await _status(store, "r2") == "running"
    assert await store.claim_next_task("r2", "w1") is not None


# --- store: invalid and repeated input ---------------------------------------


@pytest.mark.parametrize("limit", [float("nan"), float("inf"), -0.01])
async def test_rejected_budget_creates_no_run(store, limit):
    with pytest.raises(ValueError, match="budget_limit"):
        await store.create_run("bad", "idea", limit)
    snap = await store.snapshot("bad")
    assert (snap["status"], snap["phases"], snap["tasks"]) == ("unknown", [], [])


async def test_zero_budget_downgrades_every_model_that_may_be(store):
    await store.create_run("free", "idea", 0.0)
    clarify = await _complete_available(store, "free")
    await store.submit_approval("free", "clarify", "approved")
    design = await _complete_available(store, "free")
    assert {c.agent_id: c.model for c in clarify + design} == {
        "clarifying_pm": "big",  # never downgraded
        "solution_architect": "big",  # never downgraded
        "tech_lead": "small",
        "uiux_designer": "small",
    }


async def test_second_completion_changes_nothing(store):
    c = await store.claim_next_task("r1", "w1")
    args = (c.task_id, "w1", c.version, {})
    assert await store.complete_task(*args, state_writes={"prd": "first"})
    spent = await store.spend_total("r1")
    assert spent > 0

    assert not await store.complete_task(*args, state_writes={"prd": "second"})
    assert not await store.heartbeat(c.task_id, "w1")
    await store.fail_task(c.task_id, "w1", c.version, "late")

    assert await store.get_state("r1") == {"prd": ("first", 1)}
    assert await store.spend_total("r1") == spent
    assert (await store.snapshot("r1"))["tasks"][0]["status"] == "done"


@pytest.mark.parametrize("version", [1, -1])
async def test_put_state_cannot_update_a_missing_key(store, version):
    assert not await store.put_state("r1", "k", "v", expected_version=version)
    assert await store.get_state("r1") == {}


# --- mcp_tools: non-finite numbers and malformed arguments -------------------


@pytest.fixture
def tools(store):
    registered = {}

    def tool():
        return lambda fn: registered.setdefault(fn.__name__, fn)

    register_tools(SimpleNamespace(tool=tool), store)
    return registered


@pytest.mark.parametrize("text", ["-1e999", '{"a": {"b": [1, NaN]}}', "[[-Infinity]]"])
def test_parse_json_names_the_argument_it_rejects(text):
    with pytest.raises(ValueError, match="^some_arg must not contain NaN or Infinity"):
        _parse_json(text, "some_arg")


async def test_non_finite_update_keeps_the_stored_value_and_version(store, tools):
    await store.put_state("r1", "k", "old", expected_version=0)
    with pytest.raises(ValueError, match="value_json"):
        await tools["put_state"]("r1", "k", "NaN", 1)
    assert await store.get_state("r1") == {"k": ("old", 1)}
    assert json.loads(await tools["put_state"]("r1", "k", '"new"', 1)) == {"ok": True}


async def test_one_non_finite_write_blocks_the_whole_completion(store, tools):
    c = await store.claim_next_task("r1", "w1")
    writes = '{"prd": "fine", "extra": {"scores": [1, 1e999]}}'
    with pytest.raises(ValueError, match="state_writes_json"):
        await tools["complete_task"](c.task_id, "w1", c.version, "{}", writes)
    assert await store.get_state("r1") == {}
    assert await store.spend_total("r1") == 0
    assert (await store.snapshot("r1"))["tasks"][0]["status"] == "claimed"


def test_one_non_string_key_rejects_the_whole_list():
    with pytest.raises(ValueError, match="keys_json"):
        _parse_keys('["prd", 1]')


# --- run: boot, teardown and gates -------------------------------------------


class FakeProc:
    pid = 1

    def __init__(self, returncode=None):
        self.returncode = returncode
        self.terminated = 0

    def terminate(self):
        self.terminated += 1

    async def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class FakeEngine:
    """Stands in for the state server, its client and the worker processes."""

    def __init__(self):
        self.server = None
        self.boot_failures = 0
        self.spawn_error = None  # raised for the second worker
        self.created = []
        self.procs = []
        self.snapshots = []  # the last one repeats
        self.approvals = []

    async def serve(self, db_path, host, port):
        self.server = "running"
        try:
            await asyncio.Event().wait()
        finally:
            self.server = "stopped"

    async def spawn(self, *_args):
        if self.procs and self.spawn_error is not None:
            raise self.spawn_error
        self.procs.append(FakeProc())
        return self.procs[-1]

    async def __aenter__(self):
        await asyncio.sleep(0)  # let the server task start
        if self.boot_failures:
            self.boot_failures -= 1
            raise ConnectionError("not up yet")
        return self

    async def __aexit__(self, *exc):
        return None

    async def create_run(self, idea, budget_limit):
        self.created.append((idea, budget_limit))
        return "r1"

    async def get_run(self, run_id):
        snap = self.snapshots[0]
        if len(self.snapshots) > 1:
            self.snapshots.pop(0)
        if isinstance(snap, Exception):
            raise snap
        return snap

    async def submit_approval(self, *args):
        self.approvals.append(args)
        return True


@pytest.fixture
def engine(monkeypatch):
    fake = FakeEngine()
    real_sleep = asyncio.sleep
    monkeypatch.setattr(run_module, "serve", fake.serve)
    monkeypatch.setattr(run_module, "EngineClient", lambda url: fake)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake.spawn)
    monkeypatch.setattr(asyncio, "sleep", lambda _delay: real_sleep(0))
    return fake


def _snap(status="running", **gates):
    phases = [{"name": name, "gate": gate} for name, gate in gates.items()]
    return {"status": status, "phases": phases}


async def test_start_run_retries_until_the_server_is_up(engine):
    engine.boot_failures = 3
    handle = await start_run("idea", workers=2, budget_limit=5.0, port=1)
    assert engine.created == [("idea", 5.0)]
    assert handle.procs == engine.procs and len(handle.procs) == 2
    assert engine.server == "running"
    await stop_run(handle)
    assert engine.server == "stopped"


async def test_server_that_never_comes_up_is_stopped(engine):
    engine.boot_failures = 10**6
    with pytest.raises(RuntimeError, match="state server failed to start"):
        await start_run("idea", port=1)
    assert engine.server == "stopped"
    assert engine.procs == []


@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
async def test_failed_spawn_stops_the_earlier_worker_and_the_server(engine, error):
    engine.spawn_error = error()
    with pytest.raises(error):
        await start_run("idea", workers=3, port=1)
    assert [p.terminated for p in engine.procs] == [1]
    assert engine.server == "stopped"


async def test_pipeline_cleans_up_when_the_run_cannot_be_polled(engine):
    engine.snapshots = [_snap(), RuntimeError("server went away")]
    with pytest.raises(RuntimeError, match="server went away"):
        await run_pipeline("idea", workers=2, port=1)
    assert [p.terminated for p in engine.procs] == [1, 1]
    assert engine.server == "stopped"


async def test_stop_run_is_repeatable_and_leaves_exited_workers_alone(engine):
    handle = await start_run("idea", workers=1, port=1)
    exited = FakeProc(returncode=3)
    handle.procs.append(exited)
    await stop_run(handle)
    await stop_run(handle)
    assert engine.procs[0].terminated == 1
    assert (exited.terminated, exited.returncode) == (0, 3)


async def test_stop_run_without_a_server_task():
    proc = FakeProc()
    await stop_run(RunHandle("r1", "url", procs=[proc]))
    assert proc.terminated == 1


async def test_drive_gates_approves_only_pending_gates(engine):
    engine.snapshots = [
        _snap(clarify="pending", design="none"),
        _snap(clarify="approved", design="pending"),
        _snap("done"),
    ]
    final = await run_module._drive_gates("url", "r1", True, timeout=60, poll=0)
    assert final["status"] == "done"
    assert engine.approvals == [
        ("r1", "clarify", "approved"),
        ("r1", "design", "approved"),
    ]


async def test_drive_gates_times_out_at_a_gate_it_may_not_approve(engine):
    engine.snapshots = [_snap(clarify="pending")]
    final = await run_module._drive_gates("url", "r1", False, timeout=0, poll=0)
    assert final == _snap(clarify="pending")
    assert engine.approvals == []
