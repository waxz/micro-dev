"""Tests for cross-platform USB serial port discovery and selection."""

import pytest

from micro_bridge.serial_port import PortInfo, SerialSelector, select_port


def _sample_ports() -> list[PortInfo]:
    return [
        PortInfo(
            device="/dev/ttyS0",
            by_id=None,
            vid=None,
            pid=None,
            serial_number=None,
            manufacturer=None,
            description="n/a",
        ),
        PortInfo(
            device="/dev/ttyUSB0",
            by_id="/dev/serial/by-id/usb-CP2104-01FC0A94",
            vid=0x10C4,
            pid=0xEA60,
            serial_number="01FC0A94",
            manufacturer="Silicon Labs",
            description="CP2104 USB to UART Bridge Controller",
        ),
        PortInfo(
            device="COM5",
            by_id=None,
            vid=0x303A,
            pid=0x1001,
            serial_number="ABCD1234",
            manufacturer="Espressif",
            description="USB JTAG/serial debug unit",
        ),
    ]


def test_auto_select_ignores_non_usb_when_single_usb() -> None:
    ports = _sample_ports()[:2]  # ttyS0 + ttyUSB0
    chosen = select_port(SerialSelector(), ports)
    assert chosen.device == "/dev/ttyUSB0"


def test_select_requires_filter_when_multiple_usb() -> None:
    with pytest.raises(LookupError, match="Multiple USB serial devices match"):
        select_port(SerialSelector(), _sample_ports())


def test_select_by_vid_pid_and_serial() -> None:
    chosen = select_port(SerialSelector(vid_pid="10c4:ea60", serial_number="01fc0a94"), _sample_ports())
    assert chosen.device == "/dev/ttyUSB0"

    chosen_win = select_port(SerialSelector(vid_pid="0x303A:0x1001"), _sample_ports())
    assert chosen_win.device == "COM5"


def test_select_by_explicit_port_and_by_id() -> None:
    chosen = select_port(
        SerialSelector(port="/dev/serial/by-id/usb-CP2104-01FC0A94"),
        _sample_ports(),
    )
    assert chosen.device == "/dev/ttyUSB0"


def test_select_missing_raises() -> None:
    with pytest.raises(LookupError, match="No matching USB serial device"):
        select_port(SerialSelector(vid_pid="dead:beef"), _sample_ports())
