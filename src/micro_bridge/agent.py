"""USB host agent: owns serial port, arbitrates monitor vs flash, runs esptool."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import esptool

from micro_bridge.protocol import BinaryFrame, BinaryFrameType, MAX_CHUNK_BYTES
from micro_bridge.serial_port import (
    PortInfo,
    RealSerialTransport,
    SerialSelector,
    SerialTransport,
    list_serial_ports,
    select_port,
)
from micro_bridge.transport import PeerLink, TransportConfig, WsEndpoint

logger = logging.getLogger(__name__)

_ESPTOOL_MAJOR = int(str(getattr(esptool, "__version__", "5.0")).split(".", 1)[0])


@dataclass(slots=True)
class FlashSegmentState:
    address: str
    filename: str
    size: int
    sha256: str
    path: Path
    received: int = 0
    hasher: Any = field(default_factory=lambda: hashlib.sha256())
    handle: Any = None


@dataclass(slots=True)
class FlashJobState:
    job_id: int
    chip: str
    baud: int
    before: str
    after: str
    flash_mode: str | None
    flash_freq: str | None
    flash_size: str | None
    erase_all: bool
    no_stub: bool
    temp_dir: tempfile.TemporaryDirectory[str]
    segments: list[FlashSegmentState]
    current_segment_idx: int = 0

    def close_handles(self) -> None:
        for seg in self.segments:
            if seg.handle is not None:
                try:
                    seg.handle.close()
                except Exception:
                    pass
                seg.handle = None

    def cleanup(self) -> None:
        self.close_handles()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass


FlashRunner = Callable[[list[str], Callable[[str, str], Awaitable[None]]], Awaitable[int]]


async def default_esptool_runner(
    cmd: list[str],
    on_output: Callable[[str, str], Awaitable[None]],
) -> int:
    """Execute esptool subprocess and stream stdout/stderr lines live."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _pump(stream: asyncio.StreamReader | None, name: str) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.readline()
            if not chunk:
                break
            await on_output(name, chunk.decode("utf-8", errors="replace"))

    await asyncio.gather(_pump(proc.stdout, "stdout"), _pump(proc.stderr, "stderr"))
    return await proc.wait()


def build_esptool_command(port: str, job: FlashJobState) -> list[str]:
    """Build cross-platform esptool invocation compatible with esptool v4 and v5."""
    v5 = _ESPTOOL_MAJOR >= 5
    before = job.before.replace("_", "-") if v5 else job.before.replace("-", "_")
    after = job.after.replace("_", "-") if v5 else job.after.replace("-", "_")

    cmd = [sys.executable, "-m", "esptool", "--port", port, "--baud", str(job.baud)]
    if job.chip and job.chip != "auto":
        cmd.extend(["--chip", job.chip])
    cmd.extend(["--before", before, "--after", after])
    if job.no_stub:
        cmd.append("--no-stub")

    cmd.append("write-flash" if v5 else "write_flash")
    if job.erase_all:
        cmd.append("--erase-all" if v5 else "--erase_all")
    if job.flash_mode:
        cmd.extend(["--flash-mode" if v5 else "--flash_mode", job.flash_mode])
    if job.flash_freq:
        cmd.extend(["--flash-freq" if v5 else "--flash_freq", job.flash_freq])
    if job.flash_size:
        cmd.extend(["--flash-size" if v5 else "--flash_size", job.flash_size])

    for seg in job.segments:
        cmd.extend([seg.address, str(seg.path)])
    return cmd


class UsbAgent:
    """Manages a local USB serial port and serves a remote proxy over WebSocket."""

    def __init__(
        self,
        transport_config: TransportConfig,
        selector: SerialSelector | None = None,
        monitor_baud: int = 115200,
        serial_factory: Callable[[], SerialTransport] = RealSerialTransport,
        port_lister: Callable[[], list[PortInfo]] = list_serial_ports,
        flash_runner: FlashRunner = default_esptool_runner,
        ring_buffer_bytes: int = 65536,
    ) -> None:
        self.selector = selector or SerialSelector()
        self.monitor_baud = monitor_baud
        self._serial_factory = serial_factory
        self._port_lister = port_lister
        self._flash_runner = flash_runner
        self._ring_max = ring_buffer_bytes

        self._serial: SerialTransport | None = None
        self._serial_io_lock = asyncio.Lock()
        self._current_port: PortInfo | None = None
        self._current_config = {
            "baud": monitor_baud,
            "data_bits": 8,
            "parity": "N",
            "stop_bits": 1.0,
        }
        self._dtr = False
        self._rts = False

        self._exclusive_mode: str | None = None  # None | "rfc2217" | "flash"
        self._active_session_id: int | None = None
        self._monitor_subscribed = False
        self._rx_ring = bytearray()
        self._flash_jobs: dict[int, FlashJobState] = {}

        self._stop_event = asyncio.Event()
        self._reader_task: asyncio.Task[None] | None = None
        self._endpoint = WsEndpoint(
            config=transport_config,
            role="agent",
            on_json=self._on_json,
            on_binary=self._on_binary,
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
        )

    @property
    def endpoint(self) -> WsEndpoint:
        return self._endpoint

    @property
    def current_port(self) -> PortInfo | None:
        return self._current_port

    async def wait_ready(self) -> None:
        await self._endpoint.wait_ready()

    def stop(self) -> None:
        self._stop_event.set()
        self._endpoint.stop()

    async def run(self) -> None:
        self._reader_task = asyncio.create_task(self._serial_loop())
        try:
            await self._endpoint.run()
        finally:
            self._stop_event.set()
            if self._reader_task is not None:
                self._reader_task.cancel()
                try:
                    await self._reader_task
                except asyncio.CancelledError:
                    pass
            await self._close_serial()
            for job in list(self._flash_jobs.values()):
                job.cleanup()
            self._flash_jobs.clear()

    async def _on_connect(self, peer: PeerLink) -> None:
        await peer.send_json("device_status", **self._status_payload())

    async def _on_disconnect(self, peer: PeerLink) -> None:
        self._monitor_subscribed = False
        if self._exclusive_mode == "rfc2217":
            await self._release_rfc2217_session()
        for job in list(self._flash_jobs.values()):
            job.cleanup()
        self._flash_jobs.clear()

    def _status_payload(self) -> dict[str, Any]:
        port = self._current_port
        return {
            "connected": self._serial is not None and self._serial.is_open,
            "port": port.to_dict() if port else None,
            "baud": self._current_config["baud"],
            "locked_by": self._exclusive_mode,
            "monitor_paused": self._exclusive_mode is not None,
        }

    async def _notify_status(self) -> None:
        peer = self._endpoint.active_peer
        if peer is not None and not peer.closed.is_set():
            try:
                await peer.send_json("device_status", **self._status_payload())
            except Exception:
                pass

    async def _open_serial_if_needed(self) -> bool:
        if self._exclusive_mode == "flash":
            return False
        async with self._serial_io_lock:
            if self._serial is not None and self._serial.is_open:
                return True
            try:
                ports = self._port_lister()
                port_info = select_port(self.selector, ports)
                ser = self._serial_factory()
                await asyncio.to_thread(
                    ser.open,
                    port_info.device,
                    int(self._current_config["baud"]),
                    int(self._current_config["data_bits"]),
                    str(self._current_config["parity"]),
                    float(self._current_config["stop_bits"]),
                )
            except Exception as exc:
                if self._current_port is not None:
                    logger.warning("Lost serial device: %s", exc)
                    self._current_port = None
                    await self._notify_status()
                return False

            self._serial = ser
            self._current_port = port_info
            logger.info(
                "Opened USB serial %s (%s) at %d baud",
                port_info.device,
                port_info.vid_pid or port_info.description,
                self._current_config["baud"],
            )
            await self._notify_status()
            return True

    async def _close_serial(self) -> None:
        async with self._serial_io_lock:
            if self._serial is not None:
                try:
                    await asyncio.to_thread(self._serial.close)
                except Exception:
                    pass
                self._serial = None

    def _append_ring(self, data: bytes) -> None:
        if not data:
            return
        self._rx_ring.extend(data)
        overflow = len(self._rx_ring) - self._ring_max
        if overflow > 0:
            del self._rx_ring[:overflow]

    async def _serial_loop(self) -> None:
        """Continuously read serial RX and forward to either RFC2217 session or monitors."""
        while not self._stop_event.is_set():
            if self._exclusive_mode == "flash":
                await asyncio.sleep(0.05)
                continue

            if not await self._open_serial_if_needed():
                await asyncio.sleep(0.3)
                continue

            ser = self._serial
            if ser is None:
                await asyncio.sleep(0.05)
                continue

            try:
                chunk = await asyncio.to_thread(ser.read, MAX_CHUNK_BYTES)
            except Exception as exc:
                logger.warning("Serial read error on %s: %s", self._current_port.device if self._current_port else "?", exc)
                await self._close_serial()
                self._current_port = None
                await self._notify_status()
                await asyncio.sleep(0.3)
                continue

            if not chunk:
                continue

            peer = self._endpoint.active_peer
            if self._exclusive_mode == "rfc2217" and self._active_session_id is not None:
                if peer is not None and not peer.closed.is_set():
                    try:
                        await peer.send_binary(BinaryFrameType.SERIAL_RX, self._active_session_id, chunk)
                    except Exception:
                        pass
            else:
                self._append_ring(chunk)
                if self._monitor_subscribed and peer is not None and not peer.closed.is_set():
                    try:
                        await peer.send_binary(BinaryFrameType.SERIAL_RX, 0, chunk)
                    except Exception:
                        pass

    async def _release_rfc2217_session(self) -> None:
        self._exclusive_mode = None
        self._active_session_id = None
        self._current_config = {
            "baud": self.monitor_baud,
            "data_bits": 8,
            "parity": "N",
            "stop_bits": 1.0,
        }
        async with self._serial_io_lock:
            if self._serial is not None and self._serial.is_open:
                try:
                    await asyncio.to_thread(
                        self._serial.set_config,
                        self.monitor_baud,
                        8,
                        "N",
                        1.0,
                    )
                    await asyncio.to_thread(self._serial.set_dtr, False)
                    await asyncio.to_thread(self._serial.set_rts, False)
                except Exception:
                    pass
        peer = self._endpoint.active_peer
        if peer is not None and not peer.closed.is_set():
            try:
                await peer.send_json("monitor_state", paused=False, reason="rfc2217 session closed")
            except Exception:
                pass
        await self._notify_status()

    async def _on_binary(self, peer: PeerLink, frame: BinaryFrame) -> None:
        if frame.frame_type == BinaryFrameType.SERIAL_TX:
            await self._handle_serial_tx(frame.stream_id, frame.payload)
        elif frame.frame_type == BinaryFrameType.FLASH_CHUNK:
            await self._handle_flash_chunk(peer, frame.stream_id, frame.payload)

    async def _handle_serial_tx(self, stream_id: int, payload: bytes) -> None:
        if not payload:
            return
        if self._exclusive_mode == "flash":
            return
        if self._exclusive_mode == "rfc2217" and stream_id != self._active_session_id:
            return
        if self._exclusive_mode is None and stream_id != 0:
            return

        async with self._serial_io_lock:
            if self._serial is None or not self._serial.is_open:
                return
            try:
                await asyncio.to_thread(self._serial.write, payload)
                await asyncio.to_thread(self._serial.flush)
            except Exception as exc:
                logger.warning("Serial write failed: %s", exc)

    async def _handle_flash_chunk(self, peer: PeerLink, job_id: int, payload: bytes) -> None:
        job = self._flash_jobs.get(job_id)
        if job is None:
            return
        offset = 0
        while offset < len(payload) and job.current_segment_idx < len(job.segments):
            seg = job.segments[job.current_segment_idx]
            remaining = seg.size - seg.received
            take = payload[offset : offset + remaining]
            if seg.handle is None:
                seg.handle = open(seg.path, "wb")
            seg.handle.write(take)
            seg.hasher.update(take)
            seg.received += len(take)
            offset += len(take)
            if seg.received >= seg.size:
                seg.handle.close()
                seg.handle = None
                job.current_segment_idx += 1

    async def _on_json(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        msg_type = msg["type"]
        req_id = msg.get("req_id")

        if msg_type == "hello":
            await peer.send_json("hello_ack", ok=True, role="agent", status=self._status_payload())
            return

        if msg_type == "list_devices":
            ports = [p.to_dict() for p in self._port_lister()]
            await peer.send_json("devices_list", req_id=req_id, devices=ports)
            return

        if msg_type == "monitor_subscribe":
            self._monitor_subscribed = True
            replay_bytes = min(int(msg.get("replay_bytes", 4096)), self._ring_max)
            await peer.send_json(
                "monitor_subscribed",
                req_id=req_id,
                ok=True,
                baud=self._current_config["baud"],
                paused=self._exclusive_mode is not None,
                connected=self._serial is not None and self._serial.is_open,
            )
            if replay_bytes > 0 and self._rx_ring and self._exclusive_mode is None:
                tail = bytes(self._rx_ring[-replay_bytes:])
                await peer.send_binary(BinaryFrameType.SERIAL_RX, 0, tail)
            return

        if msg_type == "monitor_unsubscribe":
            self._monitor_subscribed = False
            await peer.send_json("monitor_unsubscribed", req_id=req_id, ok=True)
            return

        if msg_type == "session_open":
            await self._handle_session_open(peer, msg)
            return

        if msg_type == "session_close":
            session_id = msg.get("session_id")
            if self._exclusive_mode == "rfc2217" and session_id == self._active_session_id:
                await self._release_rfc2217_session()
            await peer.send_json("session_closed", req_id=req_id, session_id=session_id, ok=True)
            return

        if msg_type == "serial_config":
            await self._handle_serial_config(peer, msg)
            return

        if msg_type == "serial_control":
            await self._handle_serial_control(peer, msg)
            return

        if msg_type == "serial_purge":
            await self._handle_serial_purge(peer, msg)
            return

        if msg_type == "flash_start":
            await self._handle_flash_start(peer, msg)
            return

        if msg_type == "flash_exec":
            await self._handle_flash_exec(peer, msg)
            return

    async def _handle_session_open(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        session_id = int(msg["session_id"])
        if self._exclusive_mode is not None:
            await peer.send_json(
                "session_opened",
                req_id=req_id,
                session_id=session_id,
                ok=False,
                error=f"Port locked by {self._exclusive_mode}",
            )
            return

        if not await self._open_serial_if_needed():
            await peer.send_json(
                "session_opened",
                req_id=req_id,
                session_id=session_id,
                ok=False,
                error="No matching USB serial device connected",
            )
            return

        self._exclusive_mode = "rfc2217"
        self._active_session_id = session_id
        await peer.send_json("monitor_state", paused=True, reason="rfc2217 session active")

        baud = int(msg.get("baud", self.monitor_baud))
        data_bits = int(msg.get("data_bits", 8))
        parity = str(msg.get("parity", "N"))
        stop_bits = float(msg.get("stop_bits", 1.0))

        async with self._serial_io_lock:
            if self._serial is not None and self._serial.is_open:
                await asyncio.to_thread(self._serial.set_config, baud, data_bits, parity, stop_bits)
                self._current_config = {
                    "baud": baud,
                    "data_bits": data_bits,
                    "parity": parity,
                    "stop_bits": stop_bits,
                }
        await peer.send_json("session_opened", req_id=req_id, session_id=session_id, ok=True)
        await self._notify_status()

    async def _handle_serial_config(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        session_id = msg.get("session_id")
        if self._exclusive_mode != "rfc2217" or session_id != self._active_session_id:
            await peer.send_json("serial_config_ack", req_id=req_id, ok=False, error="Invalid session")
            return

        baud = int(msg.get("baud", self._current_config["baud"]))
        data_bits = int(msg.get("data_bits", self._current_config["data_bits"]))
        parity = str(msg.get("parity", self._current_config["parity"]))
        stop_bits = float(msg.get("stop_bits", self._current_config["stop_bits"]))

        async with self._serial_io_lock:
            if self._serial is None or not self._serial.is_open:
                await peer.send_json("serial_config_ack", req_id=req_id, ok=False, error="Port closed")
                return
            try:
                await asyncio.to_thread(self._serial.set_config, baud, data_bits, parity, stop_bits)
                self._current_config = {
                    "baud": baud,
                    "data_bits": data_bits,
                    "parity": parity,
                    "stop_bits": stop_bits,
                }
            except Exception as exc:
                await peer.send_json("serial_config_ack", req_id=req_id, ok=False, error=str(exc))
                return

        await peer.send_json("serial_config_ack", req_id=req_id, ok=True, **self._current_config)

    async def _handle_serial_control(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        session_id = msg.get("session_id")
        if self._exclusive_mode != "rfc2217" or session_id != self._active_session_id:
            await peer.send_json("serial_control_ack", req_id=req_id, ok=False, error="Invalid session")
            return

        async with self._serial_io_lock:
            if self._serial is None or not self._serial.is_open:
                await peer.send_json("serial_control_ack", req_id=req_id, ok=False, error="Port closed")
                return
            try:
                if "dtr" in msg and msg["dtr"] is not None:
                    val = bool(msg["dtr"])
                    await asyncio.to_thread(self._serial.set_dtr, val)
                    self._dtr = val
                if "rts" in msg and msg["rts"] is not None:
                    val = bool(msg["rts"])
                    await asyncio.to_thread(self._serial.set_rts, val)
                    self._rts = val
                if "break_on" in msg and msg["break_on"] is not None:
                    await asyncio.to_thread(self._serial.set_break, bool(msg["break_on"]))
            except Exception as exc:
                await peer.send_json("serial_control_ack", req_id=req_id, ok=False, error=str(exc))
                return

        await peer.send_json("serial_control_ack", req_id=req_id, ok=True, dtr=self._dtr, rts=self._rts)

    async def _handle_serial_purge(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        session_id = msg.get("session_id")
        if self._exclusive_mode != "rfc2217" or session_id != self._active_session_id:
            await peer.send_json("serial_purge_ack", req_id=req_id, ok=False)
            return
        async with self._serial_io_lock:
            if self._serial is not None and self._serial.is_open:
                await asyncio.to_thread(self._serial.purge, bool(msg.get("rx", True)), bool(msg.get("tx", True)))
        await peer.send_json("serial_purge_ack", req_id=req_id, ok=True)

    async def _handle_flash_start(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        job_id = int(msg["job_id"])
        if self._exclusive_mode is not None:
            await peer.send_json(
                "flash_ready",
                req_id=req_id,
                job_id=job_id,
                ok=False,
                error=f"Port busy ({self._exclusive_mode})",
            )
            return

        temp_dir = tempfile.TemporaryDirectory(prefix="micro_bridge_flash_")
        temp_path = Path(temp_dir.name)
        segments: list[FlashSegmentState] = []
        for idx, raw_seg in enumerate(msg.get("segments", [])):
            safe_name = Path(str(raw_seg["filename"])).name or f"seg_{idx}.bin"
            segments.append(
                FlashSegmentState(
                    address=str(raw_seg["address"]),
                    filename=safe_name,
                    size=int(raw_seg["size"]),
                    sha256=str(raw_seg["sha256"]).lower(),
                    path=temp_path / f"{idx:02d}_{safe_name}",
                )
            )

        if not segments:
            temp_dir.cleanup()
            await peer.send_json("flash_ready", req_id=req_id, job_id=job_id, ok=False, error="No segments provided")
            return

        job = FlashJobState(
            job_id=job_id,
            chip=str(msg.get("chip", "auto")),
            baud=int(msg.get("baud", 921600)),
            before=str(msg.get("before", "default-reset")),
            after=str(msg.get("after", "hard-reset")),
            flash_mode=msg.get("flash_mode"),
            flash_freq=msg.get("flash_freq"),
            flash_size=msg.get("flash_size"),
            erase_all=bool(msg.get("erase_all", False)),
            no_stub=bool(msg.get("no_stub", False)),
            temp_dir=temp_dir,
            segments=segments,
        )
        self._flash_jobs[job_id] = job
        await peer.send_json("flash_ready", req_id=req_id, job_id=job_id, ok=True)

    async def _handle_flash_exec(self, peer: PeerLink, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        job_id = int(msg["job_id"])
        job = self._flash_jobs.pop(job_id, None)
        if job is None:
            await peer.send_json("flash_done", req_id=req_id, job_id=job_id, ok=False, exit_code=1, error="Unknown flash job")
            return

        exit_code = 1
        ok = False
        err_msg: str | None = None
        try:
            job.close_handles()
            for seg in job.segments:
                if seg.received != seg.size:
                    raise ValueError(
                        f"Incomplete segment {seg.filename}: received {seg.received} / {seg.size} bytes"
                    )
                digest = seg.hasher.hexdigest().lower()
                if digest != seg.sha256:
                    raise ValueError(f"Checksum mismatch for {seg.filename}: expected {seg.sha256}, got {digest}")

            port_info = select_port(self.selector, self._port_lister())
            self._exclusive_mode = "flash"
            await peer.send_json("monitor_state", paused=True, reason="flashing firmware")
            await self._notify_status()
            await self._close_serial()

            cmd = build_esptool_command(port_info.device, job)

            async def _on_output(stream: str, text: str) -> None:
                if not peer.closed.is_set():
                    try:
                        await peer.send_json("flash_output", job_id=job_id, stream=stream, text=text)
                    except Exception:
                        pass

            exit_code = await self._flash_runner(cmd, _on_output)
            ok = exit_code == 0
            err_msg = None if ok else f"esptool exited with code {exit_code}"
        except Exception as exc:
            err_msg = str(exc)
        finally:
            job.cleanup()
            self._exclusive_mode = None
            await self._open_serial_if_needed()
            if not peer.closed.is_set():
                try:
                    await peer.send_json("monitor_state", paused=False, reason="flash complete")
                except Exception:
                    pass
            await self._notify_status()

        if not peer.closed.is_set():
            await peer.send_json(
                "flash_done",
                req_id=req_id,
                job_id=job_id,
                ok=ok,
                exit_code=exit_code,
                error=err_msg,
            )
