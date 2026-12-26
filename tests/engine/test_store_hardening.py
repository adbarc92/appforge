"""Regression tests for the store's phase/task state machine and transactions."""

import asyncio

import pytest

from backend.engine.phases import PhasesConfig
from backend.engine.store import Store

CFG = PhasesConfig.load("config/phases.yaml")
BASE = dict.fromkeys(CFG.all_agent_ids(), "gpt-4o")


@pytest.fixture
async def store(tmp_path):
    s = Store(str(tmp_path / "run.db"), CFG, BASE, lease_s=100.0)
    await s.connect()
    await s.create_run("r1", "Build a todo app", 200.0)
    yield s
    await s.close()


async def _complete_next(store, worker="w1", **kw):
    c = await store.claim_next_task("r1", worker)
    assert c is not None
    assert await store.complete_task(c.task_id, worker, c.version, {"ok": 1}, **kw)
    return c


async def _phases(store):
    return {p["name"]: p for p in await store._all_phases("r1")}


async def _task(store, agent_id):
    return next(t for t in await store._all_tasks("r1") if t["agent_id"] == agent_id)


async def _expire_leases(store):
    await store._db.execute("UPDATE tasks SET lease_expires=0.0 WHERE status='claimed'")
    await store._db.commit()


# --- claim input -------------------------------------------------------------


async def test_first_claim_receives_the_run_idea(store):
    c = await store.claim_next_task("r1", "w1")
    assert c.input == {"idea": "Build a todo app"}


async def test_idea_in_state_overrides_the_run_row(store):
    await store.put_state("r1", "idea", "Refined idea", expected_version=0)
    c = await store.claim_next_task("r1", "w1")
    assert c.input == {"idea": "Refined idea"}


async def test_idea_is_not_injected_into_agents_that_do_not_read_it(store):
    await _complete_next(store, state_writes={"prd": "PRD"})
    await store.submit_approval("r1", "clarify", "approved")
    c = await store.claim_next_task("r1", "w1")
    assert c.input == {"prd": "PRD"}


# --- approval gates ----------------------------------------------------------


async def test_approving_before_the_gate_is_pending_is_a_no_op(store):
    assert await store.submit_approval("r1", "clarify", "approved") is False
    phases = await _phases(store)
    assert phases["clarify"]["status"] == "open"
    assert phases["design"]["status"] == "blocked"


async def test_approving_a_later_gate_cannot_skip_phases(store):
    assert await store.submit_approval("r1", "design", "approved") is False
    assert (await _phases(store))["code"]["status"] == "blocked"


async def test_approving_an_ungated_phase_does_not_open_its_successor(store):
    assert await store.submit_approval("r1", "code", "approved") is False
    assert (await _phases(store))["test"]["status"] == "blocked"


async def test_duplicate_approval_does_not_reopen_a_completed_phase(store):
    await _complete_next(store)
    assert await store.submit_approval("r1", "clarify", "approved") is True
    for _ in range(3):
        await _complete_next(store)
    assert (await _phases(store))["design"]["status"] == "complete"

    assert await store.submit_approval("r1", "clarify", "approved") is False

    design = (await _phases(store))["design"]
    assert (design["status"], design["gate"]) == ("complete", "pending")


async def test_reject_after_approve_does_not_rerun_the_approved_phase(store):
    await _complete_next(store)
    await store.submit_approval("r1", "clarify", "approved")

    assert await store.submit_approval("r1", "clarify", "rejected") is False

    clarify = (await _phases(store))["clarify"]
    assert (clarify["status"], clarify["gate"]) == ("complete", "approved")
    assert (await _task(store, "clarifying_pm"))["status"] == "done"


async def test_reject_reruns_the_phase_and_the_gate_returns(store):
    await _complete_next(store)
    assert await store.submit_approval("r1", "clarify", "rejected") is True
    assert (await _phases(store))["clarify"]["gate"] == "rejected"

    again = await _complete_next(store)
    assert again.agent_id == "clarifying_pm"
    assert (await _phases(store))["clarify"]["gate"] == "pending"


async def test_reject_resets_the_attempts_cap(store):
    for _ in range(2):
        c = await store.claim_next_task("r1", "w1")
        await store.fail_task(c.task_id, "w1", c.version, "boom")
    await _complete_next(store)
    await store.submit_approval("r1", "clarify", "rejected")

    c = await store.claim_next_task("r1", "w1")
    await store.fail_task(c.task_id, "w1", c.version, "one transient failure")

    assert (await _task(store, "clarifying_pm"))["status"] == "ready"
    assert (await store.snapshot("r1"))["status"] == "running"


@pytest.mark.parametrize("decision", ["", "APPROVED", "modified", None])
async def test_unsupported_decision_raises_and_leaves_the_gate_pending(store, decision):
    await _complete_next(store)
    with pytest.raises(ValueError, match="decision"):
        await store.submit_approval("r1", "clarify", decision)
    assert (await _phases(store))["clarify"]["gate"] == "pending"


@pytest.mark.parametrize("decision", ["approved", "rejected"])
async def test_unknown_phase_raises(store, decision):
    with pytest.raises(ValueError, match="unknown phase"):
        await store.submit_approval("r1", "nope", decision)


async def test_approval_for_unknown_run_is_a_no_op(store):
    assert await store.submit_approval("ghost", "clarify", "approved") is False
    assert await store._all_tasks("ghost") == []


# --- retries, leases and failed runs -----------------------------------------


async def test_reaper_enforces_the_attempts_cap(store):
    for _ in range(Store.MAX_ATTEMPTS):
        assert await store.claim_next_task("r1", "w1") is not None
        await _expire_leases(store)
        assert await store.reap_expired() == 1

    task = await _task(store, "clarifying_pm")
    assert (task["status"], task["attempts"]) == ("failed", Store.MAX_ATTEMPTS)
    assert (await store.snapshot("r1"))["status"] == "failed"
    assert await store.reap_expired() == 0


async def test_failures_and_lapsed_leases_share_one_cap(store):
    c = await store.claim_next_task("r1", "w1")
    await store.fail_task(c.task_id, "w1", c.version, "boom")
    for _ in range(2):
        await store.claim_next_task("r1", "w1")
        await _expire_leases(store)
        await store.reap_expired()
    assert (await store.snapshot("r1"))["status"] == "failed"


async def test_reaper_ignores_live_leases(store):
    await store.claim_next_task("r1", "w1")
    assert await store.reap_expired() == 0
    assert (await _task(store, "clarifying_pm"))["status"] == "claimed"


async def test_zombie_cannot_complete_or_fail_a_reclaimed_task(store):
    old = await store.claim_next_task("r1", "w1")
    await _expire_leases(store)
    await store.reap_expired()
    new = await store.claim_next_task("r1", "w1")  # same worker id, newer version

    assert not await store.complete_task(old.task_id, "w1", old.version, {})
    await store.fail_task(old.task_id, "w1", old.version, "late")

    task = await _task(store, "clarifying_pm")
    assert (task["status"], task["version"]) == ("claimed", new.version)
    assert await store.spend_total("r1") == 0


async def test_failed_run_hands_out_no_more_work(store):
    await _complete_next(store)
    await store.submit_approval("r1", "clarify", "approved")
    c = await store.claim_next_task("r1", "w1")
    await store._db.execute("UPDATE tasks SET attempts=2 WHERE task_id=?", (c.task_id,))
    await store._db.commit()
    await store.fail_task(c.task_id, "w1", c.version, "final failure")

    ready = [t for t in await store._all_tasks("r1") if t["status"] == "ready"]
    assert len(ready) == 2  # the siblings are still queued...
    assert await store.claim_next_task("r1", "w2") is None  # ...but not issued


# --- transactions and reads --------------------------------------------------


def _pause_seeding(store, monkeypatch):
    """Make the next approval stop after its first writes, before commit."""
    reached, release = asyncio.Event(), asyncio.Event()

    async def paused(*_args):
        reached.set()
        await release.wait()
        raise RuntimeError("seeding failed")

    monkeypatch.setattr(store, "_seed_phase_locked", paused)
    return reached, release


async def test_cancelled_operation_is_rolled_back(store, monkeypatch):
    await _complete_next(store)
    reached, _ = _pause_seeding(store, monkeypatch)
    approval = asyncio.create_task(store.submit_approval("r1", "clarify", "approved"))
    await reached.wait()
    approval.cancel()
    with pytest.raises(asyncio.CancelledError):
        await approval

    # An unrelated commit must not carry the cancelled writes with it.
    assert await store.put_state("r1", "k", 1, expected_version=0)

    phases = await _phases(store)
    assert phases["clarify"]["gate"] == "pending"
    assert phases["design"]["status"] == "blocked"


async def test_reads_never_observe_uncommitted_writes(store, monkeypatch):
    await _complete_next(store)
    reached, release = _pause_seeding(store, monkeypatch)
    approval = asyncio.create_task(store.submit_approval("r1", "clarify", "approved"))
    await reached.wait()

    reads = {
        asyncio.create_task(store.snapshot("r1")),
        asyncio.create_task(store.get_state("r1")),
        asyncio.create_task(store.spend_total("r1")),
    }
    done, _ = await asyncio.wait(reads, timeout=0.1)
    release.set()
    with pytest.raises(RuntimeError, match="seeding failed"):
        await approval
    await asyncio.gather(*reads)

    assert not done  # every read waited for the transaction to finish
    clarify = (await store.snapshot("r1"))["phases"][0]
    assert (clarify["name"], clarify["gate"]) == ("clarify", "pending")


async def test_unserialisable_state_write_rolls_back_the_completion(store):
    c = await store.claim_next_task("r1", "w1")
    with pytest.raises(TypeError):
        await store.complete_task(
            c.task_id, "w1", c.version, {}, state_writes={"good": 1, "bad": object()}
        )
    assert (await _task(store, "clarifying_pm"))["status"] == "claimed"
    assert await store.get_state("r1") == {}
    assert await store.spend_total("r1") == 0


async def test_duplicate_run_id_leaves_the_original_intact(store):
    with pytest.raises(Exception, match="UNIQUE"):
        await store.create_run("r1", "Other idea", 1.0)
    snap = await store.snapshot("r1")
    assert snap["budget"]["limit"] == 200.0
    assert len(snap["tasks"]) == 1


async def test_get_state_distinguishes_no_keys_from_all_keys(store):
    await store.put_state("r1", "a", 1, expected_version=0)
    await store.put_state("r1", "b", None, expected_version=0)
    assert await store.get_state("r1", []) == {}
    assert await store.get_state("r1") == {"a": (1, 1), "b": (None, 1)}
    assert await store.get_state("r1", ["a", "missing"]) == {"a": (1, 1)}


async def test_snapshot_of_unknown_run_is_not_reported_as_running(store):
    snap = await store.snapshot("ghost")
    assert snap["status"] == "unknown"
    assert snap["phases"] == [] and snap["tasks"] == []


async def test_run_state_survives_a_reconnect(store, tmp_path):
    await _complete_next(store, state_writes={"prd": "PRD"})
    await store.close()

    reopened = Store(str(tmp_path / "run.db"), CFG, BASE)
    await reopened.connect()
    try:
        assert await reopened.submit_approval("r1", "clarify", "approved") is True
        c = await reopened.claim_next_task("r1", "w1")
        assert (c.phase, c.input) == ("design", {"prd": "PRD"})
    finally:
        await reopened.close()
