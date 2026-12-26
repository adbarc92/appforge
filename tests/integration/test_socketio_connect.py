"""Verify a Socket.IO client can connect to the mounted ASGI app."""

import asyncio
import socket

import pytest
import socketio

from backend.main import asgi_app
from tests.integration.app_server import running_app


@pytest.mark.asyncio
async def test_socketio_client_can_connect():
    async with running_app(asgi_app) as (_server, url):
        client = socketio.AsyncClient()
        try:
            await client.connect(url, socketio_path="/socket.io")
            assert client.connected is True
        finally:
            await client.disconnect()


async def test_port_conflict_is_reported_instead_of_hanging():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        with pytest.raises(RuntimeError, match=f"failed to start on port {port}"):
            async with asyncio.timeout(10), running_app(asgi_app, port=port):
                pytest.fail("the port was already taken")


async def test_failed_app_startup_is_reported_instead_of_hanging():
    async def broken_app(scope, receive, send):
        await receive()
        await send({"type": "lifespan.startup.failed", "message": "boom"})

    with pytest.raises(RuntimeError, match="exited before it started"):
        async with asyncio.timeout(10), running_app(broken_app):
            pytest.fail("the app never started")
