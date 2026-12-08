"""Tests for bundled PlatformIO integration (`pio`, `pio-hook`, `pio-init`)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from micro_bridge import cli, pio_cli


def test_pio_hook_exists_inside_package() -> None:
    hook = pio_cli.get_pio_hook_path()
    assert hook.is_file()
    assert hook.name == "pio_upload.py"


def test_build_pio_env_injects_hook_and_preserves_existing(tmp_path: Path) -> None:
    cfg = {"proxy": {"control_host": "127.0.0.1", "control_port": 3318}, "client": {"control": ""}}
    env = pio_cli.build_pio_env(base_env={"PATH": "/usr/bin", "PLATFORMIO_EXTRA_SCRIPTS": "pre:custom.py"}, cfg=cfg)
    assert env["PLATFORMIO_EXTRA_SCRIPTS"].startswith("pre:custom.py\npost:")
    assert str(pio_cli.get_pio_hook_path()) in env["PLATFORMIO_EXTRA_SCRIPTS"]
    assert env["MICRO_BRIDGE_CONTROL"] == "ws://127.0.0.1:3318"
    assert env["MICRO_BRIDGE_PYTHON"]


def test_pio_hook_and_pio_init_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc_hook = cli.main(["pio-hook"])
    assert rc_hook == 0
    hook_out = capsys.readouterr().out.strip()
    assert hook_out == f"post:{pio_cli.get_pio_hook_path()}"

    rc_init = cli.main(["pio-init", str(tmp_path)])
    assert rc_init == 0
    copied = tmp_path / "micro_bridge_upload.py"
    assert copied.is_file()
    assert "Uploading via micro-bridge:" in copied.read_text(encoding="utf-8")


def test_pio_passthrough_invokes_pio_with_hook_env(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_run(cmd, env=None):
        captured["cmd"] = cmd
        captured["env"] = env
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("PIO_BIN", "/fake/bin/pio")
    monkeypatch.setattr(pio_cli.subprocess, "run", fake_run)

    rc = cli.main(["pio", "run", "-d", "/tmp/demo", "-t", "upload"])
    assert rc == 0
    assert captured["cmd"] == ["/fake/bin/pio", "run", "-d", "/tmp/demo", "-t", "upload"]
    assert f"post:{pio_cli.get_pio_hook_path()}" in captured["env"]["PLATFORMIO_EXTRA_SCRIPTS"]

    # Leading flags like --version or -d must pass straight through to pio
    rc_ver = cli.main(["pio", "--version"])
    assert rc_ver == 0
    assert captured["cmd"] == ["/fake/bin/pio", "--version"]

    rc_dash_d = cli.main(["pio", "-d", "/tmp/demo", "run"])
    assert rc_dash_d == 0
    assert captured["cmd"] == ["/fake/bin/pio", "-d", "/tmp/demo", "run"]
