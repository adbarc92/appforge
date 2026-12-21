# AppForge — Project Status

> Canonical, living status document. Rewrite the **State summary** in place each session; append **Session log** entries newest-first.
> `Roadmap.md`, `CoreDesignDocument.md`, and the dated `Status-YYYY_MM_DD.md` files describe the retired LangGraph architecture: frozen history, not current.

---

## State summary

**Version:** 1.0.0 · **Branch:** `main` @ `d24ccab` · **Status: released. Feature-frozen, CI fully green, no known functional defects.**

[v1.0.0](https://github.com/adbarc92/appforge/releases/tag/v1.0.0) is tagged on `d24ccab`. No new capability is planned and nothing is in flight.

> **Correction to the 2026-07-25 handoff:** `e2e` was red because its Playwright specs asserted on the retired LangGraph chat flow, not because of `database is locked` (real, but concurrent noise). [PR #13](https://github.com/adbarc92/appforge/pull/13) rewrote the specs and gave each web run its own database.

### Readiness

| Signal | State |
|---|---|
| Backend | **156 passed**, 86.99% coverage (gate 70%) |
| Frontend | **28 passed** in 6 files |
| Lint | `ruff check` and `black --check` clean |
| Browser e2e | **4 passed** in ~1.1m |
| CI on `main` | all five green at `d24ccab`: backend 3.11/3.12, frontend, e2e, validate-config |
| Fresh clone | `uv sync && uv run appforge run "…"` → all six phases `complete`, exit 0 |
| Version | 1.0.0 (`pyproject.toml`, `frontend/package.json`, `backend/main.py`); MIT |

### What v1.0 contains

- **MCP state server** (`backend/engine/state_server.py`): FastMCP over streamable-HTTP; sole writer of a SQLite (WAL) store.
- **Worker processes** (`backend/engine/worker.py`): atomic claim + versioned CAS; lease/heartbeat + reaper give at-least-once execution with exactly-once effect.
- **Six-phase DAG** (`config/phases.yaml`) and pure scheduler (`backend/engine/scheduler.py`); approval gates after Clarify and Design, where rejection re-opens the phase.
- **16 agents** (`config/agents.yaml`): mock by default, real Anthropic behind one env flag.
- **Budget guard** (`backend/agents/budget_guard.py`, `config/budget.yaml`): 85% downgrades at claim time, 95% pauses for ack, 100% hard-stops.
- **Web UI:** `backend/main.py` bridges engine snapshots over Socket.IO to the React Flow UI.
- **Evidence:** a proof test per headline claim ([`README.md`](../README.md)) and a documented run in [`runs/2026-07-24/`](runs/2026-07-24/).

### Known gaps (accepted at 1.0, not defects)

- **Simulated token cost.** Agent costs are placeholders; real usage is not threaded into BudgetGuard. The downgrade mechanism is real; its dollar figures are not.
- **Mock by design.** Tests and the documented run use deterministic mock agents. AppForge is an orchestration architecture, not a finished app generator.
- **Single-user web bridge.** No multi-tenant hardening (per-connection dedup, reconnect durability).
- **`CancelledError` traceback on CLI teardown: cosmetic (exit 0), deliberately not fixed.** Swapping `stop_run`'s `cancel()` for graceful `server.should_exit = True` was tried and hangs the test suite: with two in-loop servers in one process the second `stop_run` never returns, as uvicorn's graceful path waits on FastMCP's streamable-HTTP session manager, which is not torn down between tests (see [`server_harness.py`](../tests/engine/server_harness.py)). A 10s timeout + cancel fallback does not rescue it; A/B on `test_budget_downgrade_live.py` + `test_concurrency_no_collision.py` confirms (graceful exits 124). **The `cancel()` is load-bearing;** solve session-manager teardown first.
- **Scratch DBs accumulate.** Each web run leaves `data/web-<uuid>.db` (+ `-wal`/`-shm`) in gitignored `data/`, kept on purpose for inspection.
- **Plan-gate body not rendered live.** The design-gate card is empty until reload: `PlanViewer` reads `adr`/`tasks`/`design_spec` only from the `project_state` path. Cosmetic.

### Next steps

None planned. If picked up again, in order:

1. Thread real Anthropic token usage into BudgetGuard.
2. Harden the web bridge for multi-user use and reconnects.
3. Refresh or archive the LangGraph-era docs.
4. Render plan-gate content live.
5. The `CancelledError` traceback, only after reading its gap entry.

---

## Session log

Entries from 2026-07-23 to 2026-07-25 (engine Plans A–D through the v1.0.0 release) are archived verbatim in [`Status-2026-07-25.md`](Status-2026-07-25.md).
