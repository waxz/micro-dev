"""Symmetric WebSocket transport supporting listen and connect modes."""

from __future__ import annotations

import asyncio
import hmac
import http
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection, connect as ws_connect
from websockets.asyncio.server import ServerConnection, serve as ws_serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from micro_bridge.protocol import PROTOCOL_VERSION, decode_binary, decode_json, encode_binary, encode_json, BinaryFrame, BinaryFrameType

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL = 25.0  # Keep Cloudflare Tunnel WS alive (<100s timeout)
DEFAULT_HEARTBEAT_TIMEOUT = 15.0


@dataclass(frozen=True, slots=True)
class TransportConfig:
    """Configuration for either listening behind cloudflared or dialing a wss:// URL."""

    mode: str  # "listen" or "connect"
    token: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    connect_url: str = ""
    ws_path: str = "/ws"
    cf_access_id: str | None = None
    cf_access_secret: str | None = None
    heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL
    heartbeat_timeout: float = DEFAULT_HEARTBEAT_TIMEOUT
    reconnect_min_delay: float = 1.0
    reconnect_max_delay: float = 30.0


class PeerLink:
    """Active bidirectional WebSocket link with thread-safe async send helpers."""

    def __init__(self, ws: ServerConnection | ClientConnection) -> None:
        self._ws = ws
        self._send_lock = asyncio.Lock()
        self.closed = asyncio.Event()
        self.last_pong = time.monotonic()

    @property
    def remote_address(self) -> str:
        addr = self._ws.remote_address
        return str(addr) if addr else "unknown"

    async def send_json(self, msg_type: str, **fields: Any) -> None:
        raw = encode_json(msg_type, **fields)
        async with self._send_lock:
            await self._ws.send(raw)

    async def send_binary(self, frame_type: BinaryFrameType, stream_id: int, payload: bytes) -> None:
        raw = encode_binary(frame_type, stream_id, payload)
        async with self._send_lock:
            await self._ws.send(raw)

    async def close(self, code: int = 1000, reason: str = "closing") -> None:
        self.closed.set()
        try:
            await self._ws.close(code=code, reason=reason)
        except Exception:
            pass


JsonHandler = Callable[[PeerLink, dict[str, Any]], Awaitable[None]]
BinaryHandler = Callable[[PeerLink, BinaryFrame], Awaitable[None]]
LifecycleHandler = Callable[[PeerLink], Awaitable[None]]


class WsEndpoint:
    """Runs a single-active-peer WebSocket endpoint in listen or connect mode."""

    def __init__(
        self,
        config: TransportConfig,
        role: str,
        on_json: JsonHandler,
        on_binary: BinaryHandler,
        on_connect: LifecycleHandler | None = None,
        on_disconnect: LifecycleHandler | None = None,
    ) -> None:
        if config.mode not in ("listen", "connect"):
            raise ValueError(f"Unsupported transport mode: {config.mode!r}")
        if not config.token:
            raise ValueError("Transport token must not be empty")
        if config.mode == "connect" and not config.connect_url:
            raise ValueError("connect_url is required in connect mode")

        self.config = config
        self.role = role
        self._on_json = on_json
        self._on_binary = on_binary
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect

        self._active_peer: PeerLink | None = None
        self._peer_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._bound_port: int | None = None
        self._ready_event = asyncio.Event()

    @property
    def active_peer(self) -> PeerLink | None:
        return self._active_peer

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    async def wait_ready(self) -> None:
        await self._ready_event.wait()

    def stop(self) -> None:
        self._stop_event.set()

    def _verify_bearer(self, auth_header: str | None) -> bool:
        if not auth_header:
            return False
        prefix = "Bearer "
        if not auth_header.startswith(prefix):
            return False
        supplied = auth_header[len(prefix) :].strip()
        return hmac.compare_digest(supplied, self.config.token)

    async def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        path = request.path.split("?", 1)[0]
        if path == "/healthz":
            return connection.respond(http.HTTPStatus.OK, "ok\n")
        if path != self.config.ws_path:
            return connection.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
        auth_header = request.headers.get("Authorization")
        if not self._verify_bearer(auth_header):
            logger.warning("Rejected unauthorized WebSocket request from %s", connection.remote_address)
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "unauthorized\n")
        return None

    async def _run_peer(self, ws: ServerConnection | ClientConnection) -> None:
        peer = PeerLink(ws)
        previous: PeerLink | None = None
        async with self._peer_lock:
            previous = self._active_peer
            self._active_peer = peer
        if previous is not None:
            logger.info("Replacing previous peer connection (%s)", previous.remote_address)
            await previous.close(code=1000, reason="replaced by newer connection")

        heartbeat_task: asyncio.Task[None] | None = None
        try:
            await peer.send_json("hello", role=self.role, version=PROTOCOL_VERSION)
            if self._on_connect is not None:
                await self._on_connect(peer)

            heartbeat_task = asyncio.create_task(self._heartbeat_loop(peer))

            async for raw in ws:
                if isinstance(raw, bytes):
                    frame = decode_binary(raw)
                    await self._on_binary(peer, frame)
                elif isinstance(raw, str):
                    msg = decode_json(raw)
                    if msg["type"] == "ping":
                        await peer.send_json("pong", ts=msg.get("ts"))
                        continue
                    if msg["type"] == "pong":
                        peer.last_pong = time.monotonic()
                        continue
                    await self._on_json(peer, msg)
        except ConnectionClosed:
            pass
        except Exception:
            logger.exception("Error handling WebSocket peer %s", peer.remote_address)
        finally:
            peer.closed.set()
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
            async with self._peer_lock:
                if self._active_peer is peer:
                    self._active_peer = None
            if self._on_disconnect is not None:
                try:
                    await self._on_disconnect(peer)
                except Exception:
                    logger.exception("Error in on_disconnect callback")

    async def _heartbeat_loop(self, peer: PeerLink) -> None:
        """Send periodic JSON pings so Cloudflare Tunnel never drops idle streams."""
        while not peer.closed.is_set() and not self._stop_event.is_set():
            await asyncio.sleep(self.config.heartbeat_interval)
            if peer.closed.is_set():
                return
            try:
                await peer.send_json("ping", ts=time.time())
            except Exception:
                await peer.close(code=1011, reason="heartbeat failed")
                return

    async def _run_server(self) -> None:
        async with ws_serve(
            self._run_peer,
            self.config.listen_host,
            self.config.listen_port,
            process_request=self._process_request,
            ping_interval=self.config.heartbeat_interval,
            ping_timeout=self.config.heartbeat_timeout,
            max_size=2 * 1024 * 1024,
        ) as server:
            sockets = server.sockets
            if sockets:
                self._bound_port = sockets[0].getsockname()[1]
            self._ready_event.set()
            logger.info(
                "WebSocket %s listening on ws://%s:%s%s",
                self.role,
                self.config.listen_host,
                self._bound_port,
                self.config.ws_path,
            )
            await self._stop_event.wait()
            if self._active_peer is not None:
                await self._active_peer.close()

    async def _run_client(self) -> None:
        self._ready_event.set()
        delay = self.config.reconnect_min_delay
        headers = Headers({"Authorization": f"Bearer {self.config.token}"})
        if self.config.cf_access_id and self.config.cf_access_secret:
            headers["CF-Access-Client-Id"] = self.config.cf_access_id
            headers["CF-Access-Client-Secret"] = self.config.cf_access_secret

        while not self._stop_event.is_set():
            try:
                logger.info("Connecting %s to %s", self.role, self.config.connect_url)
                async with ws_connect(
                    self.config.connect_url,
                    additional_headers=headers,
                    ping_interval=self.config.heartbeat_interval,
                    ping_timeout=self.config.heartbeat_timeout,
                    max_size=2 * 1024 * 1024,
                ) as ws:
                    delay = self.config.reconnect_min_delay
                    await self._run_peer(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("WebSocket connection to %s failed: %s", self.config.connect_url, exc)

            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                delay = min(delay * 2.0, self.config.reconnect_max_delay)

    async def run(self) -> None:
        if self.config.mode == "listen":
            await self._run_server()
        else:
            await self._run_client()
