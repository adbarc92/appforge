# AppForge — Agent Instructions

Read [docs/ROUTER.md](docs/ROUTER.md) first; it routes to every doc.

AppForge v1.0 (feature-frozen, MIT) is a parallel, MCP-coordinated multi-agent orchestration engine: a FastMCP streamable-HTTP state server (`backend/engine/state_server.py`) backed by SQLite (WAL) plus independent OS worker processes (`backend/engine/worker.py`) executing a six-phase DAG (`config/phases.yaml`) with approval gates and live budget downgrade.

- **Current status:** [`docs/STATUS.md`](docs/STATUS.md) (authoritative — supersedes `docs/Roadmap.md`, `docs/CoreDesignDocument.md`, and dated `docs/Status-*.md`).
- **Legacy history:** the retired LangGraph orchestrator notes are archived at [`docs/archive/legacy-langgraph-claude.md`](docs/archive/legacy-langgraph-claude.md).

## Layout
- `backend/engine/` — MCP state server (`state_server.py`), scheduler (`scheduler.py`), worker processes (`worker.py`), runner.
- `backend/agents/` — 16 agents (`config/agents.yaml`) + `budget_guard.py` (`config/budget.yaml`).
- `backend/main.py` — FastAPI + Socket.IO bridge to the React + React Flow web UI (`frontend/`).
- `appforge_mcp_server.py` — CLI entry alias for the state server (`--db`, `--host`, `--port 8800`).
- `config/` — `phases.yaml`, `agents.yaml`, `budget.yaml`.
- `tests/` (pytest), `frontend/` (Vitest), `e2e/` (Playwright).

## Commands
```bash
uv sync
uv run pytest tests/                    # Backend suite
uv run ruff check . && uv run black --check .
uv run appforge run "<idea>"            # Drive all six phases in mock mode
cd frontend && npm test                 # Frontend unit tests
cd e2e && npx playwright test           # Browser E2E
```

## Load-Bearing Constraints
- **Python uses `uv` only** (`uv run ...`); never add `requirements.txt`.
- **Single-writer SQLite state:** only `backend/engine/state_server.py` writes run state; workers coordinate via MCP tools and versioned CAS claims.
- **Do not replace `stop_run`'s task `cancel()` with `server.should_exit = True`** — graceful shutdown hangs the test suite under FastMCP's streamable-HTTP session manager (see `docs/STATUS.md`).
- **Mock mode is default** in tests and CI; real Anthropic mode sits behind an explicit env flag.
