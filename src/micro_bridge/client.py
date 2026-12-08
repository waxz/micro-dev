"""Async client helpers for flash offload, serial monitoring, and device queries."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websockets.asyncio.client import ClientConnection, connect as ws_connect
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed

from micro_bridge.protocol import (
    BinaryFrameType,
    MAX_CHUNK_BYTES,
    decode_binary,
    decode_json,
    encode_binary,
    encode_json,
)


@dataclass(frozen=True, slots=True)
class FlashSegment:
    """Single flash address + binary file pair."""

    address: str
    path: Path


@dataclass(frozen=True, slots=True)
class ClientTarget:
    """Connection target: either local proxy control socket or direct wss:// agent."""

    url: str = "ws://127.0.0.1:2218"
    token: str | None = None
    cf_access_id: str | None = None
    cf_access_secret: str | None = None

    def headers(self) -> Headers:
        hdrs = Headers()
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if self.cf_access_id and self.cf_access_secret:
            hdrs["CF-Access-Client-Id"] = self.cf_access_id
            hdrs["CF-Access-Client-Secret"] = self.cf_access_secret
        return hdrs


async def _connect(target: ClientTarget) -> ClientConnection:
    return await ws_connect(
        target.url,
        additional_headers=target.headers(),
        ping_interval=25.0,
        ping_timeout=15.0,
        max_size=2 * 1024 * 1024,
    )


async def query_devices(target: ClientTarget) -> list[dict[str, Any]]:
    """Request available serial ports from the proxy or remote agent."""
    async with await _connect(target) as ws:
        await ws.send(encode_json("list_devices", req_id=1))
        async for raw in ws:
            if isinstance(raw, str):
                msg = decode_json(raw)
                if msg["type"] == "devices_list" and msg.get("req_id") == 1:
                    if msg.get("error"):
                        raise RuntimeError(str(msg["error"]))
                    return list(msg.get("devices", []))
    return []


async def query_status(target: ClientTarget) -> dict[str, Any]:
    """Query proxy & agent connection status."""
    async with await _connect(target) as ws:
        await ws.send(encode_json("status", req_id=1))
        async for raw in ws:
            if isinstance(raw, str):
                msg = decode_json(raw)
                if msg["type"] == "status" and msg.get("req_id") == 1:
                    return msg
    raise ConnectionError("Closed before status reply")


def _sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(65536)
            if not buf:
                break
            h.update(buf)
            size += len(buf)
    return size, h.hexdigest()


async def run_flash_offload(
    target: ClientTarget,
    segments: list[FlashSegment],
    chip: str = "auto",
    baud: int = 921600,
    before: str = "default-reset",
    after: str = "hard-reset",
    flash_mode: str | None = None,
    flash_freq: str | None = None,
    flash_size: str | None = None,
    erase_all: bool = False,
    no_stub: bool = False,
    on_output: Callable[[str, str], Awaitable[None]] | None = None,
) -> tuple[bool, int, str | None]:
    """Stream firmware binaries over WebSocket and run esptool on the USB host."""
    if not segments:
        raise ValueError("At least one <address> <file> segment is required")

    manifest: list[dict[str, Any]] = []
    for seg in segments:
        if not seg.path.is_file():
            raise FileNotFoundError(f"Firmware file not found: {seg.path}")
        size, digest = _sha256_file(seg.path)
        manifest.append(
            {
                "address": seg.address,
                "filename": seg.path.name,
                "size": size,
                "sha256": digest,
            }
        )

    job_id = os.getpid() & 0x7FFFFFFF
    async with await _connect(target) as ws:
        await ws.send(
            encode_json(
                "flash_start",
                req_id=1,
                job_id=job_id,
                chip=chip,
                baud=baud,
                before=before,
                after=after,
                flash_mode=flash_mode,
                flash_freq=flash_freq,
                flash_size=flash_size,
                erase_all=erase_all,
                no_stub=no_stub,
                segments=manifest,
            )
        )

        async for raw in ws:
            if isinstance(raw, str):
                msg = decode_json(raw)
                if msg["type"] == "flash_ready" and msg.get("req_id") == 1:
                    if not msg.get("ok"):
                        return False, 1, str(msg.get("error", "flash rejected"))
                    break
        else:
            return False, 1, "Connection closed before flash_ready"

        for seg in segments:
            with open(seg.path, "rb") as fh:
                while True:
                    chunk = fh.read(MAX_CHUNK_BYTES)
                    if not chunk:
                        break
                    await ws.send(encode_binary(BinaryFrameType.FLASH_CHUNK, job_id, chunk))

        await ws.send(encode_json("flash_exec", req_id=2, job_id=job_id))

        async for raw in ws:
            if isinstance(raw, str):
                msg = decode_json(raw)
                if msg["type"] == "flash_output" and int(msg.get("job_id", -1)) == job_id:
                    if on_output is not None:
                        await on_output(str(msg.get("stream", "stdout")), str(msg.get("text", "")))
                elif msg["type"] == "flash_done" and int(msg.get("job_id", -1)) == job_id:
                    return bool(msg.get("ok")), int(msg.get("exit_code", 1)), msg.get("error")

    return False, 1, "Connection closed before flash_done"


async def run_monitor_session(
    target: ClientTarget,
    on_rx: Callable[[bytes], Awaitable[None]],
    on_state: Callable[[bool, str], Awaitable[None]] | None = None,
    replay_bytes: int = 4096,
    stop_event: asyncio.Event | None = None,
    tx_queue: asyncio.Queue[bytes] | None = None,
) -> None:
    """Attach to the multiplexed UART monitor stream with auto-reconnect."""
    stop = stop_event or asyncio.Event()
    delay = 1.0

    while not stop.is_set():
        try:
            async with await _connect(target) as ws:
                delay = 1.0
                await ws.send(encode_json("monitor_subscribe", req_id=1, replay_bytes=replay_bytes))

                async def _tx_pump() -> None:
                    if tx_queue is None:
                        await stop.wait()
                        return
                    while not stop.is_set():
                        data = await tx_queue.get()
                        if data:
                            await ws.send(encode_binary(BinaryFrameType.SERIAL_TX, 0, data))

                async def _stop_watcher() -> None:
                    await stop.wait()
                    await ws.close()

                tx_task = asyncio.create_task(_tx_pump())
                stop_task = asyncio.create_task(_stop_watcher())
                try:
                    async for raw in ws:
                        if stop.is_set():
                            break
                        if isinstance(raw, bytes):
                            frame = decode_binary(raw)
                            if frame.frame_type == BinaryFrameType.SERIAL_RX:
                                await on_rx(frame.payload)
                        elif isinstance(raw, str):
                            msg = decode_json(raw)
                            if msg["type"] == "monitor_state" and on_state is not None:
                                await on_state(bool(msg.get("paused")), str(msg.get("reason", "")))
                            elif msg["type"] == "monitor_subscribed" and on_state is not None:
                                if msg.get("paused"):
                                    await on_state(True, "port busy")
                finally:
                    stop_task.cancel()
                    tx_task.cancel()
                    await asyncio.gather(stop_task, tx_task, return_exceptions=True)
        except (ConnectionClosed, OSError, asyncio.TimeoutError):
            pass

        if stop.is_set():
            break
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            delay = min(delay * 2.0, 10.0)


def interactive_stdin_loop(loop: asyncio.AbstractEventLoop, tx_queue: asyncio.Queue[bytes], stop_event: asyncio.Event) -> Callable[[], None]:
    """Read terminal input cross-platform; Ctrl+] (0x1d) exits cleanly."""
    if not sys.stdin.isatty():
        return lambda: None

    if os.name == "nt":
        import msvcrt  # type: ignore[import-not-found]
        import threading

        def _win_reader() -> None:
            while not stop_event.is_set():
                if msvcrt.kbhit():
                    ch = msvcrt.getch()
                    if ch == b"\x1d":
                        loop.call_soon_threadsafe(stop_event.set)
                        return
                    loop.call_soon_threadsafe(tx_queue.put_nowait, ch)
                else:
                    threading.Event().wait(0.02)

        t = threading.Thread(target=_win_reader, daemon=True)
        t.start()
        return lambda: None

    import termios
    import tty

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    tty.setraw(fd)

    def _on_readable() -> None:
        try:
            data = os.read(fd, 1024)
        except OSError:
            loop.call_soon_threadsafe(stop_event.set)
            return
        if not data or b"\x1d" in data:
            loop.call_soon_threadsafe(stop_event.set)
            return
        tx_queue.put_nowait(data)

    loop.add_reader(fd, _on_readable)

    def _restore() -> None:
        try:
            loop.remove_reader(fd)
        except Exception:
            pass
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        except Exception:
            pass

    return _restore
