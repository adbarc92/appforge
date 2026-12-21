# AppForge — Agent Instructions

Read [docs/ROUTER.md](docs/ROUTER.md) first; it routes to every doc.

AppForge v1.0 is released and **feature-frozen**; nothing is in flight. [`docs/STATUS.md`](docs/STATUS.md) is authoritative. `docs/Roadmap.md`, `docs/CoreDesignDocument.md`, `docs/Status-2026_*.md`, and [`docs/archive/legacy-langgraph-claude.md`](docs/archive/legacy-langgraph-claude.md) are LangGraph-era history.

## Commands
```bash
uv run pytest tests/ && uv run ruff check . && uv run black --check .
cd frontend && npm test
cd e2e && npx playwright test
```

## Load-Bearing Constraints
- **Single-writer SQLite:** only `backend/engine/state_server.py` writes run state; workers coordinate via MCP tools and versioned CAS claims.
- **Keep `stop_run`'s task `cancel()`.** Swapping in `server.should_exit = True` hangs the test suite under FastMCP's streamable-HTTP session manager (see `docs/STATUS.md`).
