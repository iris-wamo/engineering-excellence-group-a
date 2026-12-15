from __future__ import annotations

import asyncio
import importlib
import logging
import socket

import pytest
import uvicorn
import websockets
from fastapi import FastAPI, WebSocket


async def _wait_until_started(server: uvicorn.Server) -> None:
    while not server.started:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_real_uvicorn_websocket_accepts_and_redacts_query_token(caplog):
    app_module = importlib.import_module("app.main")
    assert app_module.application is not None

    app = FastAPI()

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("connected")
        await websocket.close()

    server_socket = socket.socket()
    server_socket.bind(("127.0.0.1", 0))
    server_socket.listen()
    server_socket.setblocking(False)
    port = server_socket.getsockname()[1]

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_config=None,
            log_level="info",
            ws="auto",
        )
    )
    server_task = asyncio.create_task(server.serve(sockets=[server_socket]))
    token = "test-jwt-token-must-not-be-logged"

    try:
        await asyncio.wait_for(_wait_until_started(server), timeout=5)
        with caplog.at_level(logging.INFO, logger="uvicorn.error"):
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws?token={token}"
            ) as websocket:
                assert await websocket.recv() == "connected"
        assert token not in caplog.text
        assert "token=[REDACTED]" in caplog.text
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=5)
        server_socket.close()
