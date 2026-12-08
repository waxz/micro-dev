"""Build-side proxy: terminates WebSocket, runs RFC 2217 + local control IPC."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.server import ServerConnection, serve as ws_serve
from websockets.exceptions import ConnectionClosed

from micro_bridge.protocol import BinaryFrame, BinaryFrameType, decode_binary, decode_json, encode_binary, encode_json
from micro_bridge.rfc2217 import BackendSessionProtocol, Rfc2217Server
from micro_bridge.transport import PeerLink, TransportConfig, WsEndpoint

logger = logging.getLogger(__name__)


class BridgeProxy(BackendSessionProtocol):
    """Bridges local RFC 2217 / CLI clients to the remote USB agent over WebSocket."""

    def __init__(
        self,
        transport_config: TransportConfig,
        rfc2217_host: str = "127.0.0.1",
        rfc2217_port: int = 2217,
        control_host: str = "127.0.0.1",
        control_port: int = 2218,
    ) -> None:
        self._endpoint = WsEndpoint(
            config=transport_config,
            role="proxy",
            on_json=self._on_agent_json,
            on_binary=self._on_agent_binary,
            on_connect=self._on_agent_connect,
            on_disconnect=self._on_agent_disconnect,
        )
        self._rfc2217 = Rfc2217Server(rfc2217_host, rfc2217_port, self)
        self._control_host = control_host
        self._control_port = control_port
        self._control_bound_port: int | None = None
        self._control_server: Any = None
        self._control_clients: set[ServerConnection] = set()
        self._monitor_clients: set[ServerConnection] = set()
        self._flash_client_by_job: dict[int, ServerConnection] = {}
        self._next_req_id = 1
        self._pending_reqs: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._rfc_rx_callbacks: dict[int, Callable[[bytes], Awaitable[None]]] = {}
        self._latest_status: dict[str, Any] = {"connected": False, "agent_connected": False}
        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()

    @property
    def rfc2217_port(self) -> int | None:
        return self._rfc2217.bound_port

    @property
    def control_port(self) -> int | None:
        return self._control_bound_port

    async def wait_ready(self) -> None:
        await self._ready_event.wait()
        await self._endpoint.wait_ready()

    def stop(self) -> None:
        self._stop_event.set()
        self._endpoint.stop()

    async def run(self) -> None:
        await self._rfc2217.start()
        async with ws_serve(
            self._handle_control_client,
            self._control_host,
            self._control_port,
            max_size=2 * 1024 * 1024,
        ) as ctrl_srv:
            self._control_server = ctrl_srv
            if ctrl_srv.sockets:
                self._control_bound_port = ctrl_srv.sockets[0].getsockname()[1]
            logger.info("Local control API listening on ws://%s:%s", self._control_host, self._control_bound_port)
            self._ready_event.set()
            try:
                await self._endpoint.run()
            finally:
                for client in list(self._control_clients):
                    await client.close()
                await self._rfc2217.close()

    def _alloc_req_id(self) -> int:
        rid = self._next_req_id
        self._next_req_id += 1
        return rid

    async def _request_agent(self, msg_type: str, timeout: float = 15.0, **fields: Any) -> dict[str, Any]:
        peer = self._endpoint.active_peer
        if peer is None or peer.closed.is_set():
            raise ConnectionError("USB agent is not connected")
        req_id = self._alloc_req_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_reqs[req_id] = fut
        try:
            await peer.send_json(msg_type, req_id=req_id, **fields)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_reqs.pop(req_id, None)

    async def _on_agent_connect(self, peer: PeerLink) -> None:
        self._latest_status["agent_connected"] = True
        if self._monitor_clients:
            try:
                await peer.send_json("monitor_subscribe", req_id=self._alloc_req_id(), replay_bytes=4096)
            except Exception:
                pass

    async def _on_agent_disconnect(self, peer: PeerLink) -> None:
        self._latest_status = {"connected": False, "agent_connected": False}
        for fut in list(self._pending_reqs.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("USB agent disconnected"))
        self._pending_reqs.clear()
        await self._broadcast_control_json("device_status", **self._latest_status)

    async def _on_agent_binary(self, peer: PeerLink, frame: BinaryFrame) -> None:
        if frame.frame_type != BinaryFrameType.SERIAL_RX:
            return
        if frame.stream_id != 0:
            cb = self._rfc_rx_callbacks.get(frame.stream_id)
            if cb is not None:
                await cb(frame.payload)
            return
        if self._monitor_clients:
            raw = encode_binary(BinaryFrameType.SERIAL_RX, 0, frame.payload)
            await self._broadcast_monitor_raw(raw)

    async def _on_agent_json(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        msg_type = msg["type"]
        req_id = msg.get("req_id")

        if msg_type == "device_status":
            self._latest_status = {
                **{k: v for k, v in msg.items() if k != "type"},
                "agent_connected": True,
            }
            await self._broadcast_control_json("device_status", **self._latest_status)
            return

        if msg_type == "monitor_state":
            await self._broadcast_monitor_json("monitor_state", paused=msg.get("paused"), reason=msg.get("reason"))
            return

        if msg_type == "flash_output":
            job_id = int(msg["job_id"])
            client = self._flash_client_by_job.get(job_id)
            if client is not None:
                try:
                    await client.send(encode_json("flash_output", job_id=job_id, stream=msg.get("stream"), text=msg.get("text")))
                except Exception:
                    pass
            return

        if req_id is not None and req_id in self._pending_reqs:
            fut = self._pending_reqs[req_id]
            if not fut.done():
                fut.set_result(msg)

    async def _broadcast_monitor_raw(self, raw: bytes) -> None:
        for client in list(self._monitor_clients):
            try:
                await client.send(raw)
            except Exception:
                self._monitor_clients.discard(client)

    async def _broadcast_monitor_json(self, msg_type: str, **fields: Any) -> None:
        raw = encode_json(msg_type, **fields)
        for client in list(self._monitor_clients):
            try:
                await client.send(raw)
            except Exception:
                self._monitor_clients.discard(client)

    async def _broadcast_control_json(self, msg_type: str, **fields: Any) -> None:
        raw = encode_json(msg_type, **fields)
        for client in list(self._control_clients):
            try:
                await client.send(raw)
            except Exception:
                self._control_clients.discard(client)

    # --- BackendSessionProtocol for Rfc2217Server ---

    async def open_rfc2217_session(self, session_id: int, on_rx: Callable[[bytes], Awaitable[None]]) -> tuple[bool, str]:
        self._rfc_rx_callbacks[session_id] = on_rx
        try:
            resp = await self._request_agent("session_open", session_id=session_id, mode="rfc2217")
        except Exception as exc:
            self._rfc_rx_callbacks.pop(session_id, None)
            return False, str(exc)
        if not resp.get("ok"):
            self._rfc_rx_callbacks.pop(session_id, None)
            return False, str(resp.get("error", "open rejected"))
        return True, ""

    async def close_rfc2217_session(self, session_id: int) -> None:
        self._rfc_rx_callbacks.pop(session_id, None)
        peer = self._endpoint.active_peer
        if peer is not None and not peer.closed.is_set():
            try:
                await self._request_agent("session_close", session_id=session_id)
            except Exception:
                pass

    async def send_serial_tx(self, session_id: int, data: bytes) -> None:
        peer = self._endpoint.active_peer
        if peer is not None and not peer.closed.is_set():
            await peer.send_binary(BinaryFrameType.SERIAL_TX, session_id, data)

    async def set_serial_config(
        self,
        session_id: int,
        baud: int | None = None,
        data_bits: int | None = None,
        parity: str | None = None,
        stop_bits: float | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {"session_id": session_id}
        if baud is not None:
            fields["baud"] = baud
        if data_bits is not None:
            fields["data_bits"] = data_bits
        if parity is not None:
            fields["parity"] = parity
        if stop_bits is not None:
            fields["stop_bits"] = stop_bits
        return await self._request_agent("serial_config", **fields)

    async def set_serial_control(
        self,
        session_id: int,
        dtr: bool | None = None,
        rts: bool | None = None,
        break_on: bool | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {"session_id": session_id}
        if dtr is not None:
            fields["dtr"] = dtr
        if rts is not None:
            fields["rts"] = rts
        if break_on is not None:
            fields["break_on"] = break_on
        return await self._request_agent("serial_control", **fields)

    async def purge_serial(self, session_id: int, rx: bool, tx: bool) -> None:
        await self._request_agent("serial_purge", session_id=session_id, rx=rx, tx=tx)

    # --- Local Control API (ws://127.0.0.1:2218) ---

    async def _handle_control_client(self, client: ServerConnection) -> None:
        self._control_clients.add(client)
        owned_jobs: set[int] = set()
        try:
            await client.send(encode_json("hello", role="proxy", agent_connected=self._endpoint.active_peer is not None))
            async for raw in client:
                if isinstance(raw, bytes):
                    frame = decode_binary(raw)
                    peer = self._endpoint.active_peer
                    if peer is None or peer.closed.is_set():
                        continue
                    await peer.send_binary(frame.frame_type, frame.stream_id, frame.payload)
                    continue

                msg = decode_json(raw)
                msg_type = msg["type"]
                req_id = msg.get("req_id")

                if msg_type == "status":
                    payload = {
                        **self._latest_status,
                        "agent_connected": self._endpoint.active_peer is not None,
                    }
                    await client.send(encode_json("status", req_id=req_id, **payload))
                    continue

                if msg_type == "list_devices":
                    try:
                        resp = await self._request_agent("list_devices")
                        await client.send(encode_json("devices_list", req_id=req_id, devices=resp.get("devices", [])))
                    except Exception as exc:
                        await client.send(encode_json("devices_list", req_id=req_id, devices=[], error=str(exc)))
                    continue

                if msg_type == "monitor_subscribe":
                    was_empty = len(self._monitor_clients) == 0
                    self._monitor_clients.add(client)
                    if was_empty and self._endpoint.active_peer is not None:
                        try:
                            resp = await self._request_agent(
                                "monitor_subscribe",
                                replay_bytes=int(msg.get("replay_bytes", 4096)),
                            )
                            await client.send(encode_json("monitor_subscribed", req_id=req_id, **{k: v for k, v in resp.items() if k not in ("type", "req_id")}))
                        except Exception as exc:
                            await client.send(encode_json("monitor_subscribed", req_id=req_id, ok=False, error=str(exc)))
                    else:
                        await client.send(
                            encode_json(
                                "monitor_subscribed",
                                req_id=req_id,
                                ok=True,
                                baud=self._latest_status.get("baud", 115200),
                                paused=bool(self._latest_status.get("monitor_paused", False)),
                                connected=bool(self._latest_status.get("connected", False)),
                            )
                        )
                    continue

                if msg_type == "monitor_unsubscribe":
                    self._monitor_clients.discard(client)
                    if not self._monitor_clients and self._endpoint.active_peer is not None:
                        try:
                            await self._request_agent("monitor_unsubscribe")
                        except Exception:
                            pass
                    await client.send(encode_json("monitor_unsubscribed", req_id=req_id, ok=True))
                    continue

                if msg_type == "flash_start":
                    job_id = int(msg["job_id"])
                    self._flash_client_by_job[job_id] = client
                    owned_jobs.add(job_id)
                    try:
                        fields = {k: v for k, v in msg.items() if k not in ("type", "req_id")}
                        resp = await self._request_agent("flash_start", timeout=30.0, **fields)
                        await client.send(encode_json("flash_ready", req_id=req_id, **{k: v for k, v in resp.items() if k not in ("type", "req_id")}))
                    except Exception as exc:
                        await client.send(encode_json("flash_ready", req_id=req_id, job_id=job_id, ok=False, error=str(exc)))
                    continue

                if msg_type == "flash_exec":
                    job_id = int(msg["job_id"])
                    try:
                        resp = await self._request_agent("flash_exec", timeout=600.0, job_id=job_id)
                        await client.send(encode_json("flash_done", req_id=req_id, **{k: v for k, v in resp.items() if k not in ("type", "req_id")}))
                    except Exception as exc:
                        await client.send(encode_json("flash_done", req_id=req_id, job_id=job_id, ok=False, exit_code=1, error=str(exc)))
                    finally:
                        self._flash_client_by_job.pop(job_id, None)
                        owned_jobs.discard(job_id)
                    continue
        except ConnectionClosed:
            pass
        finally:
            self._control_clients.discard(client)
            was_subscribed = client in self._monitor_clients
            self._monitor_clients.discard(client)
            for jid in owned_jobs:
                self._flash_client_by_job.pop(jid, None)
            if was_subscribed and not self._monitor_clients and self._endpoint.active_peer is not None:
                try:
                    await self._request_agent("monitor_unsubscribe")
                except Exception:
                    pass
