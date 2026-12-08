"""PlatformIO CLI helpers (`pio`, `pio-hook`, `pio-init`) bundled with micro-bridge."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def get_pio_hook_path() -> Path:
    """Return the path to the bundled SCons upload hook inside site-packages."""
    return Path(__file__).resolve().parent / "pio_upload.py"


def find_pio_executable() -> str:
    """Locate the PlatformIO CLI executable across standard install locations."""
    env_bin = os.environ.get("PIO_BIN")
    if env_bin:
        return env_bin
    for name in ("pio", "platformio"):
        found = shutil.which(name)
        if found:
            return found
    exe_name = "pio.exe" if os.name == "nt" else "pio"
    scripts_dir = "Scripts" if os.name == "nt" else "bin"
    for candidate in (
        Path(sys.executable).resolve().parent / exe_name,
        Path.home() / ".platformio" / "penv" / scripts_dir / exe_name,
    ):
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError(
        "PlatformIO CLI ('pio') not found on PATH or ~/.platformio/penv. "
        "Install PlatformIO or set PIO_BIN=/path/to/pio."
    )


def build_pio_env(
    base_env: dict[str, str] | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build environment variables that inject the bundled upload hook into PlatformIO."""
    env = dict(os.environ if base_env is None else base_env)
    hook_spec = f"post:{get_pio_hook_path()}"
    existing = env.get("PLATFORMIO_EXTRA_SCRIPTS", "").strip()
    if existing:
        if str(get_pio_hook_path()) not in existing:
            env["PLATFORMIO_EXTRA_SCRIPTS"] = f"{existing}\n{hook_spec}"
    else:
        env["PLATFORMIO_EXTRA_SCRIPTS"] = hook_spec

    if not env.get("MICRO_BRIDGE_BIN"):
        bin_name = "micro-bridge.exe" if os.name == "nt" else "micro-bridge"
        sibling = Path(sys.executable).absolute().parent / bin_name
        if sibling.is_file():
            env["MICRO_BRIDGE_BIN"] = str(sibling)
        else:
            found = shutil.which("micro-bridge")
            if found:
                env["MICRO_BRIDGE_BIN"] = found

    env.setdefault("MICRO_BRIDGE_PYTHON", sys.executable)

    if not env.get("MICRO_BRIDGE_CONTROL") and cfg:
        client_cfg = cfg.get("client", {})
        proxy_cfg = cfg.get("proxy", {})
        ctrl = client_cfg.get("control") or (
            f"ws://{proxy_cfg.get('control_host', '127.0.0.1')}:{int(proxy_cfg.get('control_port', 2218))}"
        )
        env["MICRO_BRIDGE_CONTROL"] = str(ctrl)

    return env


def run_pio_passthrough(pio_args: list[str], cfg: dict[str, Any] | None = None) -> int:
    """Execute `pio` with micro-bridge's upload hook injected via PLATFORMIO_EXTRA_SCRIPTS."""
    pio_bin = find_pio_executable()
    env = build_pio_env(cfg=cfg)
    res = subprocess.run([pio_bin, *pio_args], env=env)
    return res.returncode


def init_pio_project(project_dir: Path, filename: str = "micro_bridge_upload.py") -> Path:
    """Copy the self-contained upload hook into a PlatformIO project directory."""
    target_dir = project_dir.expanduser().resolve()
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Project directory not found: {target_dir}")
    dest = target_dir / filename
    dest.write_text(get_pio_hook_path().read_text(encoding="utf-8"), encoding="utf-8")
    return dest
