"""PlatformIO extra_script (post:) to offload ESP32 uploads via micro-bridge.

Usage in platformio.ini:
    [env:m5stack-grey]
    platform = espressif32@^6.9.0
    board = m5stack-grey
    framework = arduino
    extra_scripts = post:../../integrations/platformio/micro_bridge_upload.py
    monitor_port = rfc2217://127.0.0.1:2217
    ; Optional overrides:
    ; custom_bridge_control = ws://127.0.0.1:2218
    ; custom_bridge_bin = /path/to/micro-bridge
    upload_speed = 921600
"""

import os
import shutil
import subprocess
import sys

Import("env")  # type: ignore[name-defined]  # noqa: F821


def _resolve_bridge_cmd(env):
    explicit = env.GetProjectOption("custom_bridge_bin", "") or os.environ.get("MICRO_BRIDGE_BIN", "")
    if explicit:
        return [env.subst(explicit)]
    found = shutil.which("micro-bridge")
    if found:
        return [found]
    return [sys.executable, "-m", "micro_bridge.cli"]


def _normalize_flash_freq(raw_freq):
    if not raw_freq:
        return None
    text = str(raw_freq).strip().lower()
    if text.endswith("l"):
        text = text[:-1]
    if text.isdigit():
        mhz = int(text) // 1_000_000
        return f"{mhz}m"
    return text


def _micro_bridge_upload(target, source, env):
    control_url = env.GetProjectOption("custom_bridge_control", "") or os.environ.get(
        "MICRO_BRIDGE_CONTROL", "ws://127.0.0.1:2218"
    )
    board = env.BoardConfig()
    chip = env.GetProjectOption("board_build.mcu", "") or board.get("build.mcu", "auto")
    baud = str(env.GetProjectOption("upload_speed", "921600"))
    flash_mode = env.GetProjectOption("board_build.flash_mode", "") or board.get("build.flash_mode", None)
    flash_freq = _normalize_flash_freq(
        env.GetProjectOption("board_build.f_flash", "") or board.get("build.f_flash", None)
    )
    flash_size = env.GetProjectOption("board_upload.flash_size", "") or board.get("upload.flash_size", None)

    cmd = _resolve_bridge_cmd(env) + [
        "flash",
        "--control",
        control_url,
        "--chip",
        str(chip),
        "--baud",
        baud,
    ]
    if flash_mode:
        cmd.extend(["--flash-mode", str(flash_mode)])
    if flash_freq:
        cmd.extend(["--flash-freq", str(flash_freq)])
    if flash_size:
        cmd.extend(["--flash-size", str(flash_size)])

    targets = set(COMMAND_LINE_TARGETS)  # type: ignore[name-defined]  # noqa: F821
    if "uploadfs" in targets:
        fs_start = env.subst("$FS_START") or "0x290000"
        cmd.extend([fs_start, str(source[0])])
    else:
        for offset, image_path in env.get("FLASH_EXTRA_IMAGES", []):
            cmd.extend([str(offset), env.subst(str(image_path))])
        app_offset = env.subst("$ESP32_APP_OFFSET") or "0x10000"
        cmd.extend([str(app_offset), str(source[0])])

    print("Uploading via micro-bridge:", " ".join(cmd))
    res = subprocess.run(cmd)
    return res.returncode


_upload_action = env.VerboseAction(_micro_bridge_upload, "Uploading $SOURCE via micro-bridge")  # type: ignore[name-defined]  # noqa: F821
for _target_name in ("upload", "uploadfs"):
    _alias_nodes = env.Alias(_target_name)  # type: ignore[name-defined]  # noqa: F821
    if _alias_nodes:
        _alias_nodes[0].get_executor().set_action_list([_upload_action])
