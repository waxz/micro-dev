"""Tests for `micro-bridge detect` and `micro-bridge-detect` CLI."""

import json
from pathlib import Path

import pytest

from micro_bridge import cli, detect
from micro_bridge.config import load_config
from micro_bridge.serial_port import PortInfo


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
            description="CP2104 UART Bridge",
        ),
    ]


def test_detect_json_and_flags_only(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(detect, "list_serial_ports", _sample_ports)

    rc = cli.main(["detect", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    assert payload[0]["vid_pid"] == "10c4:ea60"
    assert payload[0]["agent_flags"] == "--vid-pid 10c4:ea60 --serial 01FC0A94"

    rc_flags = detect.main(["--flags-only"])
    assert rc_flags == 0
    assert capsys.readouterr().out.strip() == "--vid-pid 10c4:ea60 --serial 01FC0A94"


def test_detect_write_respects_config_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(detect, "list_serial_ports", _sample_ports)
    cfg_path = tmp_path / "custom.toml"

    rc = cli.main(["--config", str(cfg_path), "detect", "--write"])
    assert rc == 0
    out = capsys.readouterr().out
    assert str(cfg_path) in out

    data, resolved = load_config(str(cfg_path))
    assert resolved == cfg_path
    assert data["device"]["vid_pid"] == "10c4:ea60"
    assert data["device"]["serial"] == "01FC0A94"


def test_detect_no_usb_returns_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(detect, "list_serial_ports", lambda: [_sample_ports()[0]])
    assert detect.main([]) == 1
    assert detect.main(["--all"]) == 0
