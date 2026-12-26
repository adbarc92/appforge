"""Render documented-run artifacts from a run_pipeline result (no live deps)."""

from __future__ import annotations

import json
from pathlib import Path

from backend.atomic_io import atomic_write_text

_PHASE_ORDER = ["clarify", "design", "code", "test", "deploy", "iterate"]


def _dag_mermaid() -> str:
    edges = "\n".join(
        f"    {a} --> {b}" for a, b in zip(_PHASE_ORDER, _PHASE_ORDER[1:], strict=False)
    )
    return f"```mermaid\nflowchart LR\n{edges}\n```\n"


def write_run_docs(result: dict, out_dir: str) -> list[str]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    snap = result["snapshot"]
    pids = result.get("worker_pids", [])

    def pid_for(owner: str | None) -> str:
        # isdecimal, not int(): "w-1" would index from the end and credit the
        # work to the wrong process.
        if owner and owner.startswith("w") and owner[1:].isdecimal():
            index = int(owner[1:])
            if index < len(pids):
                return f"pid {pids[index]}"
        return owner or "-"

    lines = [
        f"# AppForge run `{result['run_id']}`",
        "",
        f"**Status:** {snap['status']}  •  **Workers (PIDs):** {pids}",
        "",
        "## Phases",
        "",
        "| phase | status | gate |",
        "|---|---|---|",
    ]
    lines += [f"| {p['name']} | {p['status']} | {p['gate']} |" for p in snap["phases"]]
    lines += [
        "",
        "## Tasks (agent → worker PID → model)",
        "",
        "| agent | phase | status | worker | model |",
        "|---|---|---|---|---|",
    ]
    for t in snap["tasks"]:
        lines.append(
            f"| {t['agent_id']} | {t['phase']} | {t['status']} | "
            f"{pid_for(t.get('owner'))} | {t.get('model')} |"
        )
    lines += ["", "## Phase dependency graph", "", _dag_mermaid()]

    summary_p = out / "run-summary.md"
    atomic_write_text(summary_p, "\n".join(lines) + "\n")
    snap_p = out / "snapshot.json"
    atomic_write_text(snap_p, json.dumps(snap, indent=2))
    dag_p = out / "dag.md"
    atomic_write_text(dag_p, _dag_mermaid())
    return [str(summary_p), str(snap_p), str(dag_p)]
