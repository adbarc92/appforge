"""Artifact rendering: atomic writes, PID attribution, and the UI phase number."""

import os

import pytest

from backend.engine import webbridge as wb
from backend.engine.document import write_run_docs


def _snapshot(owner="w0", phases=(), status="running"):
    return {
        "run_id": "r1",
        "status": status,
        "phases": [{"name": n, "status": s, "gate": g} for n, s, g in phases],
        "tasks": [
            {
                "agent_id": "qa_test",
                "phase": "test",
                "status": "done",
                "owner": owner,
                "model": None,
            }
        ],
    }


@pytest.mark.parametrize(
    ("owner", "shown"),
    [
        ("w0", "pid 111"),
        ("w1", "pid 222"),
        ("w2", "w2"),  # out of range
        ("w-1", "w-1"),  # must not index from the end
        ("w", "w"),
        ("worker", "worker"),
        ("", "-"),
        (None, "-"),
    ],
)
def test_owner_is_attributed_to_the_right_pid(tmp_path, owner, shown):
    result = {"run_id": "r1", "snapshot": _snapshot(owner), "worker_pids": [111, 222]}
    write_run_docs(result, str(tmp_path))
    summary = (tmp_path / "run-summary.md").read_text(encoding="utf-8")
    assert f"| qa_test | test | done | {shown} | None |" in summary


def test_failed_write_keeps_the_previous_artifact(tmp_path, monkeypatch):
    result = {"run_id": "r1", "snapshot": _snapshot(), "worker_pids": [1]}
    write_run_docs(result, str(tmp_path))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    def fail(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    result["run_id"] = "r2"
    with pytest.raises(OSError, match="disk full"):
        write_run_docs(result, str(tmp_path))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    ("phases", "expected"),
    [
        ([], 3),
        ([("clarify", "open", "prd")], 3),
        ([("clarify", "complete", "approved"), ("design", "open", "plan")], 4),
        ([("clarify", "complete", "approved"), ("design", "complete", "pending")], 4),
        ([("deploy", "complete", "none"), ("iterate", "complete", "none")], 10),
    ],
)
def test_project_state_reports_the_furthest_phase(phases, expected):
    state = wb.to_project_state(_snapshot(phases=phases), "idea", {})
    assert state["phase"] == expected
