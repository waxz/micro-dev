"""End-to-end integration tests for agent <-> proxy, RFC 2217, monitor, and flash offload."""

from __future__ import annotations

import asyncio
import queue
from pathlib import Path
from typing import Any

import pytest
import serial

from micro_bridge.agent import UsbAgent
from micro_bridge.client import ClientTarget, FlashSegment, query_devices, query_status, run_flash_offload, run_monitor_session
from micro_bridge.proxy import BridgeProxy
from micro_bridge.serial_port import PortInfo, SerialSelector
from micro_bridge.transport import TransportConfig


class FakeSerialTransport:
    """In-memory serial device recording baudrate, DTR/RTS transitions, and RX/TX."""

    def __init__(self) -> None:
        self._open = False
        self.baudrate = 115200
        self.bytesize = 8
        self.parity = "N"
        self.stopbits = 1.0
        self.dtr = False
        self.rts = False
        self.break_on = False
        self.rx_queue: queue.Queue[bytes] = queue.Queue()
        self.tx_history: list[bytes] = []
        self.control_log: list[tuple[str, Any]] = []
        self.config_log: list[tuple[int, int, str, float]] = []
        self.open_count = 0
        self.close_count = 0
        self.fail_next_read = False

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self, port: str, baudrate: int, bytesize: int, parity: str, stopbits: float) -> None:
        self._open = True
        self.open_count += 1
        self.set_config(baudrate, bytesize, parity, stopbits)

    def close(self) -> None:
        if self._open:
            self._open = False
            self.close_count += 1

    def read(self, size: int) -> bytes:
        if self.fail_next_read:
            self.fail_next_read = False
            raise serial.SerialException("Simulated USB disconnect")
        if not self._open:
            return b""
        try:
            return self.rx_queue.get(timeout=0.03)
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> int:
        if not self._open:
            raise serial.SerialException("Port closed")
        self.tx_history.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def set_config(self, baudrate: int, bytesize: int, parity: str, stopbits: float) -> None:
        self.baudrate = baudrate
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.config_log.append((baudrate, bytesize, parity, stopbits))

    def set_dtr(self, value: bool) -> None:
        self.dtr = value
        self.control_log.append(("dtr", value))

    def set_rts(self, value: bool) -> None:
        self.rts = value
        self.control_log.append(("rts", value))

    def set_break(self, value: bool) -> None:
        self.break_on = value
        self.control_log.append(("break", value))

    def get_modem_state(self) -> dict[str, bool]:
        return {"cts": False, "dsr": False, "ri": False, "cd": False}

    def purge(self, rx: bool, tx: bool) -> None:
        if rx:
            while not self.rx_queue.empty():
                try:
                    self.rx_queue.get_nowait()
                except queue.Empty:
                    break
        self.control_log.append(("purge", (rx, tx)))


def _fake_ports() -> list[PortInfo]:
    return [
        PortInfo(
            device="/dev/ttyUSB0",
            by_id="/dev/serial/by-id/usb-CP2104-TEST",
            vid=0x10C4,
            pid=0xEA60,
            serial_number="TEST001",
            manufacturer="Silicon Labs",
            description="CP2104 Test Bridge",
        )
    ]


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise TimeoutError("Condition not met within timeout")


async def test_rfc2217_dtr_rts_baud_and_iac_escaping() -> None:
    fake_serial = FakeSerialTransport()
    agent = UsbAgent(
        transport_config=TransportConfig(mode="listen", token="tok", listen_host="127.0.0.1", listen_port=0),
        selector=SerialSelector(vid_pid="10c4:ea60"),
        monitor_baud=115200,
        serial_factory=lambda: fake_serial,
        port_lister=_fake_ports,
    )
    agent_task = asyncio.create_task(agent.run())
    await agent.wait_ready()
    agent_port = agent.endpoint.bound_port
    assert agent_port is not None

    proxy = BridgeProxy(
        transport_config=TransportConfig(mode="connect", token="tok", connect_url=f"ws://127.0.0.1:{agent_port}/ws"),
        rfc2217_port=0,
        control_port=0,
    )
    proxy_task = asyncio.create_task(proxy.run())
    await proxy.wait_ready()

    try:
        ctrl = ClientTarget(url=f"ws://127.0.0.1:{proxy.control_port}")
        await _wait_until(lambda: fake_serial.is_open)
        status = await query_status(ctrl)
        assert status["agent_connected"] is True
        assert status["connected"] is True

        devices = await query_devices(ctrl)
        assert len(devices) == 1
        assert devices[0]["serial_number"] == "TEST001"

        # Exercise a real pyserial rfc2217:// client against our server
        def _exercise_rfc2217() -> bytes:
            with serial.serial_for_url(f"rfc2217://127.0.0.1:{proxy.rfc2217_port}", baudrate=115200, timeout=2.0) as s:
                # ESP32 auto-bootloader strapping pattern
                s.dtr = False
                s.rts = True
                s.dtr = True
                s.rts = False
                s.baudrate = 921600
                # Test 0xFF Telnet IAC byte escaping both directions
                payload = b"\x00\xff\xffESP_SYNC\r\n"
                s.write(payload)
                s.flush()
                fake_serial.rx_queue.put(b"\xff\x01BOOT_OK\xff")
                return s.read(10)

        rx = await asyncio.to_thread(_exercise_rfc2217)
        assert rx == b"\xff\x01BOOT_OK\xff"
        assert b"\x00\xff\xffESP_SYNC\r\n" in b"".join(fake_serial.tx_history)
        assert ("dtr", False) in fake_serial.control_log
        assert ("rts", True) in fake_serial.control_log
        assert ("dtr", True) in fake_serial.control_log
        assert ("rts", False) in fake_serial.control_log
        assert any(cfg[0] == 921600 for cfg in fake_serial.config_log)

        # Closing RFC2217 restores monitor baud (115200)
        await _wait_until(lambda: fake_serial.baudrate == 115200)
    finally:
        proxy.stop()
        agent.stop()
        await asyncio.gather(proxy_task, agent_task, return_exceptions=True)


async def test_symmetric_reverse_direction_monitor_and_flash_offload(tmp_path: Path) -> None:
    """Test proxy=listen / agent=connect (Cloudflare on VPS), monitor arbitration, and flash offload."""
    fake_serial = FakeSerialTransport()
    captured_cmd: list[str] = []
    captured_bytes: list[bytes] = []

    async def fake_flash_runner(cmd: list[str], on_output) -> int:
        captured_cmd.extend(cmd)
        # Verify agent closed the serial handle before invoking esptool!
        assert not fake_serial.is_open
        bin_idx = cmd.index("0x10000") + 1
        captured_bytes.append(Path(cmd[bin_idx]).read_bytes())
        await on_output("stdout", "Connecting...\n")
        await on_output("stdout", "Hard resetting via RTS pin...\n")
        return 0

    proxy = BridgeProxy(
        transport_config=TransportConfig(mode="listen", token="sym-tok", listen_host="127.0.0.1", listen_port=0),
        rfc2217_port=0,
        control_port=0,
    )
    proxy_task = asyncio.create_task(proxy.run())
    await proxy.wait_ready()
    proxy_ws_port = proxy._endpoint.bound_port
    assert proxy_ws_port is not None

    agent = UsbAgent(
        transport_config=TransportConfig(
            mode="connect",
            token="sym-tok",
            connect_url=f"ws://127.0.0.1:{proxy_ws_port}/ws",
        ),
        selector=SerialSelector(vid_pid="10c4:ea60"),
        serial_factory=lambda: fake_serial,
        port_lister=_fake_ports,
        flash_runner=fake_flash_runner,
    )
    agent_task = asyncio.create_task(agent.run())
    await agent.wait_ready()

    try:
        ctrl = ClientTarget(url=f"ws://127.0.0.1:{proxy.control_port}")
        await _wait_until(lambda: fake_serial.is_open)

        # Put boot data into ring before attaching monitor
        fake_serial.rx_queue.put(b"ROM:boot\r\n")
        await asyncio.sleep(0.1)

        rx_chunks: list[bytes] = []
        state_events: list[tuple[bool, str]] = []
        mon_stop = asyncio.Event()
        tx_queue: asyncio.Queue[bytes] = asyncio.Queue()

        async def _on_rx(data: bytes) -> None:
            rx_chunks.append(data)

        async def _on_state(paused: bool, reason: str) -> None:
            state_events.append((paused, reason))

        mon_task = asyncio.create_task(
            run_monitor_session(
                target=ctrl,
                on_rx=_on_rx,
                on_state=_on_state,
                replay_bytes=4096,
                stop_event=mon_stop,
                tx_queue=tx_queue,
            )
        )

        await _wait_until(lambda: b"ROM:boot\r\n" in b"".join(rx_chunks))
        await tx_queue.put(b"help\n")
        await _wait_until(lambda: b"help\n" in b"".join(fake_serial.tx_history))

        # Now flash a firmware binary (> 32 KiB to exercise multi-chunk streaming + sha256)
        fw_path = tmp_path / "firmware.bin"
        fw_data = b"ESP32_APP_" * 5000  # 50,000 bytes
        fw_path.write_bytes(fw_data)

        flash_logs: list[str] = []

        async def _on_flash_out(stream: str, text: str) -> None:
            flash_logs.append(text)

        ok, code, err = await run_flash_offload(
            target=ctrl,
            segments=[FlashSegment(address="0x10000", path=fw_path)],
            chip="esp32s3",
            baud=921600,
            flash_mode="qio",
            flash_freq="80m",
            flash_size="8MB",
            on_output=_on_flash_out,
        )
        assert ok is True
        assert code == 0
        assert err is None
        assert captured_bytes == [fw_data]
        assert "--chip" in captured_cmd and "esp32s3" in captured_cmd
        assert "Hard resetting via RTS pin...\n" in flash_logs

        # Monitor paused during flash, then resumed automatically and keeps receiving!
        await _wait_until(lambda: any(paused is True for paused, _ in state_events) and state_events[-1][0] is False)
        await _wait_until(lambda: fake_serial.is_open)

        fake_serial.rx_queue.put(b"APP:started\r\n")
        await _wait_until(lambda: b"APP:started\r\n" in b"".join(rx_chunks))

        mon_stop.set()
        await mon_task
    finally:
        agent.stop()
        proxy.stop()
        await asyncio.gather(agent_task, proxy_task, return_exceptions=True)


async def test_usb_disconnect_and_re_enumeration_recovery() -> None:
    fake_serial = FakeSerialTransport()
    ports_present = True

    def _dynamic_ports() -> list[PortInfo]:
        return _fake_ports() if ports_present else []

    agent = UsbAgent(
        transport_config=TransportConfig(mode="listen", token="rec-tok", listen_host="127.0.0.1", listen_port=0),
        selector=SerialSelector(vid_pid="10c4:ea60"),
        serial_factory=lambda: fake_serial,
        port_lister=_dynamic_ports,
    )
    agent_task = asyncio.create_task(agent.run())
    await agent.wait_ready()

    try:
        await _wait_until(lambda: fake_serial.is_open)
        first_opens = fake_serial.open_count

        # Simulate native USB disconnect + re-enumeration
        ports_present = False
        fake_serial.fail_next_read = True
        await _wait_until(lambda: not fake_serial.is_open)

        ports_present = True
        await _wait_until(lambda: fake_serial.is_open and fake_serial.open_count > first_opens)
    finally:
        agent.stop()
        await asyncio.gather(agent_task, return_exceptions=True)
