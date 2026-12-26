"""End-to-end Socket.IO tests: client sends events, server emits expected responses."""

import asyncio

import pytest
import socketio

from tests.integration.app_server import running_app


@pytest.fixture
async def server_and_client():
    from backend.main import asgi_app  # reimport inside test to reset state if needed

    async with running_app(asgi_app) as (server, url):
        client = socketio.AsyncClient()
        try:
            await client.connect(url, socketio_path="/socket.io")
            yield server, client
        finally:
            await client.disconnect()


@pytest.mark.asyncio
async def test_start_project_emits_project_created(server_and_client):
    server, client = server_and_client
    received: list[dict] = []
    client.on("project_created", lambda data: received.append(data))

    await client.emit("start_project", {"idea": "build a todo app"})
    for _ in range(50):
        await asyncio.sleep(0.05)
        if received:
            break
    assert received, "expected project_created event"
    assert "project_id" in received[0]
    assert len(received[0]["project_id"]) > 0


@pytest.mark.asyncio
async def test_start_project_with_empty_idea_returns_error(server_and_client):
    server, client = server_and_client
    ack = await client.call("start_project", {"idea": ""}, timeout=2)
    assert ack == {"error": "idea required"}


@pytest.mark.asyncio
async def test_load_project_unknown_returns_error(server_and_client):
    server, client = server_and_client
    ack = await client.call("load_project", {"project_id": "does-not-exist"}, timeout=2)
    assert ack == {"error": "project not found"}
