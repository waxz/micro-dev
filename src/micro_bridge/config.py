"""TOML configuration loading, discovery, and updates for micro-bridge."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

DEFAULT_CONFIG_FILENAMES = (
    Path("micro-bridge.toml"),
    Path.home() / ".config" / "micro-bridge" / "config.toml",
)


def resolve_config_path(explicit: str | None = None) -> Path | None:
    """Find the active config file from --config, MICRO_BRIDGE_CONFIG, or default locations."""
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Config file not found: {path}")
        return path

    env_path = os.environ.get("MICRO_BRIDGE_CONFIG")
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"MICRO_BRIDGE_CONFIG file not found: {path}")
        return path

    for candidate in DEFAULT_CONFIG_FILENAMES:
        if candidate.is_file():
            return candidate
    return None


def load_config(explicit: str | None = None) -> tuple[dict[str, Any], Path | None]:
    """Load TOML configuration if present, returning (data, resolved_path)."""
    path = resolve_config_path(explicit)
    if path is None:
        return {}, None
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid config root in {path}: expected TOML table")
    return data, path


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_config_toml(data: dict[str, Any]) -> str:
    """Serialize known micro-bridge config sections cleanly as TOML."""
    auth = data.get("auth", {})
    device = data.get("device", {})
    agent = data.get("agent", {})
    proxy = data.get("proxy", {})
    client = data.get("client", {})

    lines = [
        "# micro-bridge configuration",
        "",
        "[auth]",
        f"token = {_toml_str(str(auth.get('token', '')))}",
    ]
    if auth.get("cf_access_id"):
        lines.append(f"cf_access_id = {_toml_str(str(auth['cf_access_id']))}")
    if auth.get("cf_access_secret"):
        lines.append(f"cf_access_secret = {_toml_str(str(auth['cf_access_secret']))}")

    lines.extend(
        [
            "",
            "[device]",
            f"port = {_toml_str(str(device.get('port', '')))}",
            f"vid_pid = {_toml_str(str(device.get('vid_pid', '')))}",
            f"serial = {_toml_str(str(device.get('serial', '')))}",
            f"desc = {_toml_str(str(device.get('desc', '')))}",
            f"baud = {int(device.get('baud', 115200))}",
            "",
            "[agent]",
            f"mode = {_toml_str(str(agent.get('mode', 'listen')))}",
            f"listen = {_toml_str(str(agent.get('listen', '127.0.0.1:8765')))}",
            f"connect = {_toml_str(str(agent.get('connect', '')))}",
            f"ws_path = {_toml_str(str(agent.get('ws_path', '/ws')))}",
            "",
            "[proxy]",
            f"mode = {_toml_str(str(proxy.get('mode', 'connect')))}",
            f"listen = {_toml_str(str(proxy.get('listen', '127.0.0.1:8765')))}",
            f"connect = {_toml_str(str(proxy.get('connect', 'ws://127.0.0.1:8765/ws')))}",
            f"ws_path = {_toml_str(str(proxy.get('ws_path', '/ws')))}",
            f"rfc2217_host = {_toml_str(str(proxy.get('rfc2217_host', '127.0.0.1')))}",
            f"rfc2217_port = {int(proxy.get('rfc2217_port', 2217))}",
            f"control_host = {_toml_str(str(proxy.get('control_host', '127.0.0.1')))}",
            f"control_port = {int(proxy.get('control_port', 2218))}",
            "",
            "[client]",
            f"control = {_toml_str(str(client.get('control', 'ws://127.0.0.1:2218')))}",
            f"connect = {_toml_str(str(client.get('connect', '')))}",
            "",
        ]
    )
    return "\n".join(lines)


def write_device_config(
    target_path: Path,
    vid_pid: str | None = None,
    serial_number: str | None = None,
    port: str | None = None,
    desc: str | None = None,
) -> Path:
    """Create or update a micro-bridge TOML config file with detected USB device fields."""
    target_path = target_path.expanduser()
    if target_path.is_file():
        with open(target_path, "rb") as fh:
            data = tomllib.load(fh)
        if not isinstance(data, dict):
            data = {}
    else:
        data = {}

    auth = dict(data.get("auth", {}))
    if not auth.get("token"):
        auth["token"] = secrets.token_urlsafe(24)
    data["auth"] = auth

    device = dict(data.get("device", {}))
    device["vid_pid"] = vid_pid or ""
    device["serial"] = serial_number or ""
    # Only pin explicit port if we lack VID:PID (e.g. non-USB UART)
    device["port"] = "" if vid_pid else (port or "")
    device["desc"] = desc or ""
    device.setdefault("baud", 115200)
    data["device"] = device

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(render_config_toml(data), encoding="utf-8")
    return target_path
