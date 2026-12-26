"""Entry alias: `python appforge_mcp_server.py [--db ...] [--port ...]` runs the state server."""

from backend.engine.state_server import main

if __name__ == "__main__":
    main()
