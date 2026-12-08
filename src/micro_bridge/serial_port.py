"""Cross-platform serial port discovery, selection, and async wrapper."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import serial
from serial.tools import list_ports


@dataclass(frozen=True, slots=True)
class PortInfo:
    """Normalized metadata for a discovered serial port."""

    device: str
    by_id: str | None
    vid: int | None
    pid: int | None
    serial_number: str | None
    manufacturer: str | None
    description: str

    @property
    def vid_pid(self) -> str | None:
        if self.vid is None or self.pid is None:
            return None
        return f"{self.vid:04x}:{self.pid:04x}"

    def to_dict(self) -> dict[str, object]:
        return {
            "device": self.device,
            "by_id": self.by_id,
            "vid": self.vid,
            "pid": self.pid,
            "vid_pid": self.vid_pid,
            "serial_number": self.serial_number,
            "manufacturer": self.manufacturer,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class SerialSelector:
    """Filter criteria for selecting a target USB serial device."""

    port: str | None = None
    vid_pid: str | None = None
    serial_number: str | None = None
    description_substr: str | None = None


def _linux_by_id_map() -> dict[str, str]:
    """Map resolved device paths (/dev/ttyUSB0) to stable /dev/serial/by-id symlinks."""
    by_id_dir = Path("/dev/serial/by-id")
    mapping: dict[str, str] = {}
    if not by_id_dir.is_dir():
        return mapping
    try:
        for entry in sorted(by_id_dir.iterdir()):
            if entry.is_symlink():
                target = str(entry.resolve())
                mapping.setdefault(target, str(entry))
    except OSError:
        pass
    return mapping


def list_serial_ports() -> list[PortInfo]:
    """Enumerate available serial ports across Linux, macOS, and Windows."""
    by_id_map = _linux_by_id_map()
    ports: list[PortInfo] = []
    for info in list_ports.comports():
        resolved = os.path.realpath(info.device) if info.device else info.device
        ports.append(
            PortInfo(
                device=info.device,
                by_id=by_id_map.get(resolved),
                vid=info.vid,
                pid=info.pid,
                serial_number=info.serial_number,
                manufacturer=info.manufacturer,
                description=info.description or "",
            )
        )
    ports.sort(key=lambda p: p.device)
    return ports


def _normalize_vid_pid(raw: str) -> str:
    cleaned = raw.strip().lower().replace("0x", "")
    parts = cleaned.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid VID:PID filter {raw!r}; expected e.g. '10c4:ea60'")
    return f"{int(parts[0], 16):04x}:{int(parts[1], 16):04x}"


def select_port(selector: SerialSelector, ports: list[PortInfo] | None = None) -> PortInfo:
    """Resolve exactly one serial port matching the selector criteria."""
    available = ports if ports is not None else list_serial_ports()

    if selector.port:
        requested = os.path.realpath(selector.port) if os.path.exists(selector.port) else selector.port
        for p in available:
            if p.device == selector.port or p.by_id == selector.port or os.path.realpath(p.device) == requested:
                return p
        # Allow explicit device path even if list_ports didn't enumerate it (e.g. symlink/custom tty)
        if os.path.exists(selector.port):
            return PortInfo(
                device=requested,
                by_id=selector.port if selector.port != requested else None,
                vid=None,
                pid=None,
                serial_number=None,
                manufacturer=None,
                description="explicit device",
            )
        raise LookupError(f"Configured serial port {selector.port!r} not found")

    # Prefer USB-backed ports when auto-selecting
    candidates = [p for p in available if p.vid is not None and p.pid is not None]

    if selector.vid_pid:
        target_vp = _normalize_vid_pid(selector.vid_pid)
        candidates = [p for p in candidates if p.vid_pid == target_vp]

    if selector.serial_number:
        target_sn = selector.serial_number.strip().lower()
        candidates = [p for p in candidates if (p.serial_number or "").strip().lower() == target_sn]

    if selector.description_substr:
        needle = selector.description_substr.strip().lower()
        candidates = [p for p in candidates if needle in p.description.lower()]

    if not candidates:
        raise LookupError("No matching USB serial device found")
    if len(candidates) > 1:
        summary = ", ".join(f"{p.device} ({p.vid_pid or 'no-vid'} sn={p.serial_number or '-'})" for p in candidates)
        raise LookupError(f"Multiple USB serial devices match; specify --port, --vid-pid, or --serial: {summary}")
    return candidates[0]


class SerialTransport(Protocol):
    """Abstract synchronous serial handle implemented by real hardware or test doubles."""

    @property
    def is_open(self) -> bool: ...

    def open(self, port: str, baudrate: int, bytesize: int, parity: str, stopbits: float) -> None: ...

    def close(self) -> None: ...

    def read(self, size: int) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def flush(self) -> None: ...

    def set_config(self, baudrate: int, bytesize: int, parity: str, stopbits: float) -> None: ...

    def set_dtr(self, value: bool) -> None: ...

    def set_rts(self, value: bool) -> None: ...

    def set_break(self, value: bool) -> None: ...

    def get_modem_state(self) -> dict[str, bool]: ...

    def purge(self, rx: bool, tx: bool) -> None: ...


class RealSerialTransport:
    """Thread-safe wrapper around pyserial.Serial."""

    def __init__(self) -> None:
        self._ser: serial.Serial | None = None

    @property
    def is_open(self) -> bool:
        return self._ser is not None and self._ser.is_open

    def open(
        self,
        port: str,
        baudrate: int = 115200,
        bytesize: int = 8,
        parity: str = "N",
        stopbits: float = 1.0,
    ) -> None:
        self.close()
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = baudrate
        ser.bytesize = bytesize
        ser.parity = parity
        ser.stopbits = stopbits
        ser.timeout = 0.05
        ser.write_timeout = 2.0
        # Avoid toggling DTR/RTS unexpectedly when opening idle/monitor port
        ser.dtr = False
        ser.rts = False
        ser.open()
        self._ser = ser

    def close(self) -> None:
        if self._ser is not None:
            try:
                if self._ser.is_open:
                    self._ser.close()
            finally:
                self._ser = None

    def read(self, size: int = 4096) -> bytes:
        if self._ser is None or not self._ser.is_open:
            return b""
        waiting = self._ser.in_waiting
        to_read = max(1, min(size, waiting)) if waiting else 1
        data = self._ser.read(to_read)
        if data and self._ser.in_waiting:
            data += self._ser.read(min(size - len(data), self._ser.in_waiting))
        return data

    def write(self, data: bytes) -> int:
        if self._ser is None or not self._ser.is_open:
            raise serial.SerialException("Serial port is not open")
        return self._ser.write(data)

    def flush(self) -> None:
        if self._ser is not None and self._ser.is_open:
            self._ser.flush()

    def set_config(self, baudrate: int, bytesize: int, parity: str, stopbits: float) -> None:
        if self._ser is None or not self._ser.is_open:
            raise serial.SerialException("Serial port is not open")
        self._ser.apply_settings(
            {
                "baudrate": baudrate,
                "bytesize": bytesize,
                "parity": parity,
                "stopbits": stopbits,
            }
        )

    def set_dtr(self, value: bool) -> None:
        if self._ser is None or not self._ser.is_open:
            raise serial.SerialException("Serial port is not open")
        self._ser.dtr = value

    def set_rts(self, value: bool) -> None:
        if self._ser is None or not self._ser.is_open:
            raise serial.SerialException("Serial port is not open")
        self._ser.rts = value

    def set_break(self, value: bool) -> None:
        if self._ser is None or not self._ser.is_open:
            raise serial.SerialException("Serial port is not open")
        self._ser.break_condition = value

    def get_modem_state(self) -> dict[str, bool]:
        if self._ser is None or not self._ser.is_open:
            return {"cts": False, "dsr": False, "ri": False, "cd": False}
        return {
            "cts": bool(self._ser.cts),
            "dsr": bool(self._ser.dsr),
            "ri": bool(self._ser.ri),
            "cd": bool(self._ser.cd),
        }

    def purge(self, rx: bool, tx: bool) -> None:
        if self._ser is None or not self._ser.is_open:
            return
        if rx:
            self._ser.reset_input_buffer()
        if tx:
            self._ser.reset_output_buffer()
