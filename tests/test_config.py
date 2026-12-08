"""Tests for TOML configuration loading, writing, and CLI precedence."""

from pathlib import Path

import pytest

from micro_bridge.cli import _build_client_target, _build_transport_config, build_parser
from micro_bridge.config import load_config, write_device_config


def test_write_device_config_creates_and_preserves_existing_sections(tmp_path: Path) -> None:
    cfg_path = tmp_path / "micro-bridge.toml"
    write_device_config(cfg_path, vid_pid="10c4:ea60", serial_number="01FC0A94", desc="CP2104")

    data, resolved = load_config(str(cfg_path))
    assert resolved == cfg_path
    generated_token = data["auth"]["token"]
    assert len(generated_token) >= 16
    assert data["device"]["vid_pid"] == "10c4:ea60"
    assert data["device"]["serial"] == "01FC0A94"
    assert data["device"]["port"] == ""

    # Customize proxy URL and re-run device update -> auth & proxy stay intact
    text = cfg_path.read_text(encoding="utf-8").replace(
        'connect = "ws://127.0.0.1:8765/ws"',
        'connect = "wss://esp.example.com/ws"',
    )
    cfg_path.write_text(text, encoding="utf-8")

    write_device_config(cfg_path, vid_pid="303a:1001", serial_number="NEW123")
    updated, _ = load_config(str(cfg_path))
    assert updated["auth"]["token"] == generated_token
    assert updated["proxy"]["connect"] == "wss://esp.example.com/ws"
    assert updated["device"]["vid_pid"] == "303a:1001"
    assert updated["device"]["serial"] == "NEW123"


def test_load_config_auto_discovers_cwd_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "micro-bridge.toml"
    write_device_config(cfg_path, vid_pid="10c4:ea60", serial_number="ABC")

    monkeypatch.chdir(tmp_path)
    data, resolved = load_config()
    assert resolved == Path("micro-bridge.toml")
    assert data["device"]["serial"] == "ABC"

    custom = tmp_path / "custom.toml"
    write_device_config(custom, vid_pid="1a86:7523", serial_number=None, port="/dev/ttyUSB1")
    monkeypatch.setenv("MICRO_BRIDGE_CONFIG", str(custom))
    env_data, env_resolved = load_config()
    assert env_resolved == custom
    assert env_data["device"]["vid_pid"] == "1a86:7523"


def test_cli_precedence_cli_over_env_over_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "bridge.toml"
    write_device_config(cfg_path, vid_pid="10c4:ea60", serial_number="01FC0A94")
    cfg, _ = load_config(str(cfg_path))

    parser = build_parser()
    # Config alone provides token + listen/connect mode
    args = parser.parse_args(["agent", "--config", str(cfg_path)])
    assert args.config == str(cfg_path)
    tc = _build_transport_config(args, cfg, role="agent")
    assert tc.mode == "listen"
    assert tc.listen_port == 8765
    assert tc.token == cfg["auth"]["token"]

    # Env overrides config token
    monkeypatch.setenv("MICRO_BRIDGE_TOKEN", "env-token")
    tc_env = _build_transport_config(args, cfg, role="agent")
    assert tc_env.token == "env-token"

    # CLI overrides env and config mode
    args_cli = parser.parse_args(["--config", str(cfg_path), "proxy", "--token", "cli-token", "--connect", "wss://a/ws"])
    tc_cli = _build_transport_config(args_cli, cfg, role="proxy")
    assert tc_cli.mode == "connect"
    assert tc_cli.connect_url == "wss://a/ws"
    assert tc_cli.token == "cli-token"

    # Client target picks up custom proxy control port from config
    cfg["proxy"]["control_port"] = 3318
    cfg["client"]["control"] = ""
    stat_args = parser.parse_args(["status"])
    target = _build_client_target(stat_args, cfg)
    assert target.url == "ws://127.0.0.1:3318"
