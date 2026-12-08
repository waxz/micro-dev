"""Tests for WebSocket transport authentication, healthcheck, and headers."""

import asyncio
import http

import pytest
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import InvalidStatus

from micro_bridge.transport import TransportConfig, WsEndpoint


async def test_listen_rejects_unauthorized_and_accepts_valid_token() -> None:
    received: list[dict] = []

    async def on_json(peer, msg):
        received.append(msg)

    async def on_binary(peer, frame):
        pass

    ep = WsEndpoint(
        config=TransportConfig(mode="listen", token="secret-123", listen_host="127.0.0.1", listen_port=0),
        role="agent",
        on_json=on_json,
        on_binary=on_binary,
    )
    task = asyncio.create_task(ep.run())
    await ep.wait_ready()
    port = ep.bound_port
    assert port is not None

    try:
        # Missing / wrong bearer token -> HTTP 401
        with pytest.raises(InvalidStatus) as exc_info:
            async with ws_connect(f"ws://127.0.0.1:{port}/ws", additional_headers={"Authorization": "Bearer wrong"}):
                pass
        assert exc_info.value.response.status_code == http.HTTPStatus.UNAUTHORIZED

        # Wrong path -> HTTP 404
        with pytest.raises(InvalidStatus) as exc_info_404:
            async with ws_connect(f"ws://127.0.0.1:{port}/other", additional_headers={"Authorization": "Bearer secret-123"}):
                pass
        assert exc_info_404.value.response.status_code == http.HTTPStatus.NOT_FOUND

        # Valid token connects and receives hello
        async with ws_connect(f"ws://127.0.0.1:{port}/ws", additional_headers={"Authorization": "Bearer secret-123"}) as ws:
            hello = await ws.recv()
            assert '"type":"hello"' in hello
    finally:
        ep.stop()
        await task


async def test_healthz_endpoint_returns_200() -> None:
    ep = WsEndpoint(
        config=TransportConfig(mode="listen", token="tok", listen_host="127.0.0.1", listen_port=0),
        role="proxy",
        on_json=lambda p, m: asyncio.sleep(0),
        on_binary=lambda p, f: asyncio.sleep(0),
    )
    task = asyncio.create_task(ep.run())
    await ep.wait_ready()
    port = ep.bound_port

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        await writer.drain()
        resp = await reader.read(1024)
        writer.close()
        await writer.wait_closed()
        assert b"200 OK" in resp
        assert resp.endswith(b"ok\n")
    finally:
        ep.stop()
        await task
