"""Command-line interface for micro-bridge."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import Any

from micro_bridge.agent import UsbAgent
from micro_bridge.client import (
    ClientTarget,
    FlashSegment,
    interactive_stdin_loop,
    query_devices,
    query_status,
    run_flash_offload,
    run_monitor_session,
)
from micro_bridge.config import load_config
from micro_bridge.detect import add_detect_args, run_detect
from micro_bridge.pio_cli import get_pio_hook_path, init_pio_project, run_pio_passthrough
from micro_bridge.proxy import BridgeProxy
from micro_bridge.serial_port import SerialSelector, list_serial_ports
from micro_bridge.transport import TransportConfig


def _pick(*values: Any) -> Any:
    """Return the first non-None, non-empty-string value."""
    for val in values:
        if val is not None and val != "":
            return val
    return None


def _add_config_arg(parser: argparse.ArgumentParser, suppress_default: bool = False) -> None:
    kwargs: dict[str, Any] = {
        "metavar": "PATH",
        "help": "Path to TOML config file (default: ./micro-bridge.toml or ~/.config/micro-bridge/config.toml)",
    }
    if suppress_default:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("-c", "--config", **kwargs)


def _add_transport_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--listen", metavar="HOST:PORT", help="Listen for WebSocket (e.g. 127.0.0.1:8765 behind cloudflared)")
    group.add_argument("--connect", metavar="WS_URL", help="Connect to remote WebSocket (e.g. wss://esp.example.com/ws)")
    parser.add_argument("--ws-path", default=None, help="WebSocket HTTP path in listen mode (default: /ws)")
    parser.add_argument("--token", default=None, help="Shared Bearer token (or MICRO_BRIDGE_TOKEN / config)")
    parser.add_argument("--cf-access-id", default=None, help="Optional Cloudflare Access Client ID header")
    parser.add_argument("--cf-access-secret", default=None, help="Optional Cloudflare Access Client Secret header")


def _add_client_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--control", default=None, help="Local proxy control URL (default: ws://127.0.0.1:2218)")
    parser.add_argument("--connect", metavar="WS_URL", default=None, help="Connect directly to remote agent wss:// URL")
    parser.add_argument("--token", default=None, help="Bearer token for direct wss:// connections")
    parser.add_argument("--cf-access-id", default=None)
    parser.add_argument("--cf-access-secret", default=None)


def _build_transport_config(args: argparse.Namespace, cfg: dict[str, Any], role: str) -> TransportConfig:
    auth_cfg = cfg.get("auth", {})
    role_cfg = cfg.get(role, {})

    token = _pick(args.token, os.environ.get("MICRO_BRIDGE_TOKEN"), auth_cfg.get("token"))
    if not token:
        raise SystemExit("Error: --token, MICRO_BRIDGE_TOKEN, or [auth].token in config is required")

    cf_access_id = _pick(args.cf_access_id, os.environ.get("CF_ACCESS_CLIENT_ID"), auth_cfg.get("cf_access_id"))
    cf_access_secret = _pick(
        args.cf_access_secret,
        os.environ.get("CF_ACCESS_CLIENT_SECRET"),
        auth_cfg.get("cf_access_secret"),
    )
    ws_path = _pick(args.ws_path, role_cfg.get("ws_path"), "/ws")

    if args.listen:
        mode = "listen"
        listen_addr = args.listen
        connect_url = ""
    elif args.connect:
        mode = "connect"
        listen_addr = ""
        connect_url = args.connect
    else:
        cfg_listen = role_cfg.get("listen", "")
        cfg_connect = role_cfg.get("connect", "")
        mode = role_cfg.get("mode") or ("listen" if cfg_listen and not cfg_connect else "connect" if cfg_connect else "")
        listen_addr = cfg_listen
        connect_url = cfg_connect

    if mode == "listen":
        if not listen_addr or ":" not in str(listen_addr):
            raise SystemExit("Error: --listen HOST:PORT (or [agent]/[proxy].listen in config) is required")
        host, raw_port = str(listen_addr).rsplit(":", 1)
        return TransportConfig(
            mode="listen",
            token=str(token),
            listen_host=host,
            listen_port=int(raw_port),
            ws_path=str(ws_path),
        )

    if mode == "connect":
        if not connect_url:
            raise SystemExit("Error: --connect WS_URL (or [agent]/[proxy].connect in config) is required")
        return TransportConfig(
            mode="connect",
            token=str(token),
            connect_url=str(connect_url),
            cf_access_id=cf_access_id,
            cf_access_secret=cf_access_secret,
        )

    raise SystemExit("Error: specify --listen or --connect (or configure [agent]/[proxy] in config)")


def _build_client_target(args: argparse.Namespace, cfg: dict[str, Any]) -> ClientTarget:
    auth_cfg = cfg.get("auth", {})
    client_cfg = cfg.get("client", {})
    proxy_cfg = cfg.get("proxy", {})

    connect_url = _pick(args.connect, client_cfg.get("connect"))
    if connect_url:
        token = _pick(args.token, os.environ.get("MICRO_BRIDGE_TOKEN"), auth_cfg.get("token"))
        if not token:
            raise SystemExit("Error: --token, MICRO_BRIDGE_TOKEN, or [auth].token is required when using --connect")
        return ClientTarget(
            url=str(connect_url),
            token=str(token),
            cf_access_id=_pick(args.cf_access_id, os.environ.get("CF_ACCESS_CLIENT_ID"), auth_cfg.get("cf_access_id")),
            cf_access_secret=_pick(
                args.cf_access_secret,
                os.environ.get("CF_ACCESS_CLIENT_SECRET"),
                auth_cfg.get("cf_access_secret"),
            ),
        )

    default_proxy_control = f"ws://{proxy_cfg.get('control_host', '127.0.0.1')}:{int(proxy_cfg.get('control_port', 2218))}"
    control_url = _pick(
        args.control,
        os.environ.get("MICRO_BRIDGE_CONTROL"),
        client_cfg.get("control"),
        default_proxy_control,
    )
    return ClientTarget(url=str(control_url))


def _parse_segments(items: list[str]) -> list[FlashSegment]:
    if len(items) % 2 != 0 or not items:
        raise SystemExit("Error: flash segments must be pairs of <address> <file>")
    return [FlashSegment(address=items[i], path=Path(items[i + 1])) for i in range(0, len(items), 2)]


async def _cmd_agent(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    transport_cfg = _build_transport_config(args, cfg, role="agent")
    dev_cfg = cfg.get("device", {})
    selector = SerialSelector(
        port=_pick(args.port, dev_cfg.get("port")),
        vid_pid=_pick(args.vid_pid, dev_cfg.get("vid_pid")),
        serial_number=_pick(args.serial, dev_cfg.get("serial")),
        description_substr=_pick(args.desc, dev_cfg.get("desc")),
    )
    baud = int(_pick(args.baud, dev_cfg.get("baud"), 115200))
    agent = UsbAgent(transport_config=transport_cfg, selector=selector, monitor_baud=baud)
    await agent.run()
    return 0


async def _cmd_proxy(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    transport_cfg = _build_transport_config(args, cfg, role="proxy")
    proxy_cfg = cfg.get("proxy", {})
    proxy = BridgeProxy(
        transport_config=transport_cfg,
        rfc2217_host=str(_pick(args.rfc2217_host, proxy_cfg.get("rfc2217_host"), "127.0.0.1")),
        rfc2217_port=int(_pick(args.rfc2217_port, proxy_cfg.get("rfc2217_port"), 2217)),
        control_host=str(_pick(args.control_host, proxy_cfg.get("control_host"), "127.0.0.1")),
        control_port=int(_pick(args.control_port, proxy_cfg.get("control_port"), 2218)),
    )
    await proxy.run()
    return 0


async def _cmd_devices(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    if args.local:
        ports = [p.to_dict() for p in list_serial_ports()]
    else:
        target = _build_client_target(args, cfg)
        ports = await query_devices(target)

    if not ports:
        print("No serial devices found.")
        return 0
    for p in ports:
        vp = p.get("vid_pid") or "-"
        sn = p.get("serial_number") or "-"
        desc = p.get("description") or ""
        by_id = f"  by-id={p['by_id']}" if p.get("by_id") else ""
        print(f"{p['device']}  vid:pid={vp}  serial={sn}  {desc}{by_id}")
    return 0


async def _cmd_status(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    target = _build_client_target(args, cfg)
    st = await query_status(target)
    print(f"agent_connected: {st.get('agent_connected')}")
    print(f"usb_connected:   {st.get('connected')}")
    print(f"baud:            {st.get('baud')}")
    print(f"locked_by:       {st.get('locked_by')}")
    print(f"port:            {st.get('port')}")
    return 0


async def _cmd_flash(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    target = _build_client_target(args, cfg)
    segments = _parse_segments(args.segments)

    async def _on_out(stream: str, text: str) -> None:
        dest = sys.stderr if stream == "stderr" else sys.stdout
        dest.write(text)
        dest.flush()

    ok, code, err = await run_flash_offload(
        target=target,
        segments=segments,
        chip=args.chip,
        baud=args.baud,
        before=args.before,
        after=args.after,
        flash_mode=args.flash_mode,
        flash_freq=args.flash_freq,
        flash_size=args.flash_size,
        erase_all=args.erase_all,
        no_stub=args.no_stub,
        on_output=_on_out,
    )
    if not ok and err:
        print(f"\nFlash failed: {err}", file=sys.stderr)
    return code


async def _cmd_monitor(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    target = _build_client_target(args, cfg)
    stop_event = asyncio.Event()
    tx_queue: asyncio.Queue[bytes] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    print("micro-bridge monitor connected (press Ctrl+] to exit)", flush=True)
    restore_tty = interactive_stdin_loop(loop, tx_queue, stop_event)

    async def _on_rx(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    async def _on_state(paused: bool, reason: str) -> None:
        msg = (
            f"\r\n[micro-bridge: monitor paused ({reason})]\r\n"
            if paused
            else f"\r\n[micro-bridge: monitor resumed ({reason})]\r\n"
        )
        sys.stderr.write(msg)
        sys.stderr.flush()

    try:
        await run_monitor_session(
            target=target,
            on_rx=_on_rx,
            on_state=_on_state,
            replay_bytes=args.replay,
            stop_event=stop_event,
            tx_queue=tx_queue,
        )
    finally:
        restore_tty()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="micro-bridge",
        description="Cross-platform USB serial proxy bridge for remote ESP32 development",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    _add_config_arg(parser, suppress_default=False)

    sub_parent = argparse.ArgumentParser(add_help=False)
    _add_config_arg(sub_parent, suppress_default=True)

    sub = parser.add_subparsers(dest="command", required=True)

    # agent
    p_agent = sub.add_parser("agent", parents=[sub_parent], help="Run USB host agent where the ESP32 is connected")
    _add_transport_args(p_agent)
    p_agent.add_argument("--port", default=None, help="Explicit serial device path (e.g. /dev/ttyUSB0, COM3)")
    p_agent.add_argument("--vid-pid", default=None, help="Match USB VID:PID (e.g. 10c4:ea60)")
    p_agent.add_argument("--serial", default=None, help="Match USB serial number (e.g. 01FC0A94)")
    p_agent.add_argument("--desc", default=None, help="Match substring in USB device description")
    p_agent.add_argument("--baud", type=int, default=None, help="Default monitor baudrate (default: 115200)")

    # proxy
    p_proxy = sub.add_parser("proxy", parents=[sub_parent], help="Run build-side proxy exposing RFC 2217 & control API")
    _add_transport_args(p_proxy)
    p_proxy.add_argument("--rfc2217-host", default=None, help="RFC 2217 bind host (default: 127.0.0.1)")
    p_proxy.add_argument("--rfc2217-port", type=int, default=None, help="RFC 2217 TCP port (default: 2217)")
    p_proxy.add_argument("--control-host", default=None, help="Local control WS bind host (default: 127.0.0.1)")
    p_proxy.add_argument("--control-port", type=int, default=None, help="Local control WS port (default: 2218)")

    # devices
    p_dev = sub.add_parser("devices", parents=[sub_parent], help="List serial devices locally or on the remote USB agent")
    p_dev.add_argument("--local", action="store_true", help="List local serial ports on this machine")
    _add_client_target_args(p_dev)

    # status
    p_stat = sub.add_parser("status", parents=[sub_parent], help="Show proxy and USB agent status")
    _add_client_target_args(p_stat)

    # flash
    p_flash = sub.add_parser("flash", parents=[sub_parent], help="Offload firmware flash to run esptool directly on the USB host")
    _add_client_target_args(p_flash)
    p_flash.add_argument("--chip", default="auto", help="Target chip (e.g. esp32, esp32s3, esp32c3, auto)")
    p_flash.add_argument("--baud", type=int, default=921600, help="Flash baudrate on USB host (default: 921600)")
    p_flash.add_argument("--before", default="default-reset")
    p_flash.add_argument("--after", default="hard-reset")
    p_flash.add_argument("--flash-mode", dest="flash_mode", default=None)
    p_flash.add_argument("--flash-freq", dest="flash_freq", default=None)
    p_flash.add_argument("--flash-size", dest="flash_size", default=None)
    p_flash.add_argument("--erase-all", action="store_true")
    p_flash.add_argument("--no-stub", action="store_true")
    p_flash.add_argument("segments", nargs="+", metavar="ADDR FILE", help="Pairs of <offset> <binary_file>")

    # monitor
    p_mon = sub.add_parser("monitor", parents=[sub_parent], help="Attach to remote UART monitor (auto-pauses during flash)")
    _add_client_target_args(p_mon)
    p_mon.add_argument("--replay", type=int, default=4096, help="Recent RX bytes to replay on attach (default: 4096)")

    # detect
    p_detect = sub.add_parser(
        "detect",
        parents=[sub_parent],
        help="Detect USB serial VID:PID, serial number, and write config/flags",
    )
    add_detect_args(p_detect)

    # pio
    p_pio = sub.add_parser(
        "pio",
        parents=[sub_parent],
        add_help=False,
        help="Run PlatformIO (`pio ...`) with micro-bridge upload hook injected automatically",
    )
    p_pio.add_argument("pio_args", nargs=argparse.REMAINDER, help="Arguments passed directly to `pio`")

    # pio-hook
    sub.add_parser(
        "pio-hook",
        parents=[sub_parent],
        help="Print the `post:...` extra_scripts spec for the installed upload hook",
    )

    # pio-init
    p_pio_init = sub.add_parser(
        "pio-init",
        parents=[sub_parent],
        help="Copy self-contained micro_bridge_upload.py into a PlatformIO project",
    )
    p_pio_init.add_argument("project_dir", nargs="?", default=".", help="Target PlatformIO project directory (default: .)")
    p_pio_init.add_argument("--filename", default="micro_bridge_upload.py", help="Output script filename")

    return parser


def _split_pio_passthrough(raw_argv: list[str]) -> tuple[list[str], list[str] | None]:
    """If `pio` is the selected subcommand, preserve all trailing flags for PlatformIO."""
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in ("-c", "--config"):
            i += 2
            continue
        if tok.startswith("--config="):
            i += 1
            continue
        if tok in ("-v", "--verbose"):
            i += 1
            continue
        if tok.startswith("-"):
            return raw_argv, None
        if tok == "pio":
            return raw_argv[: i + 1], raw_argv[i + 1 :]
        return raw_argv, None
    return raw_argv, None


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parse_argv, passthrough_pio_args = _split_pio_passthrough(raw_argv)
    parser = build_parser()
    args = parser.parse_args(parse_argv)
    if passthrough_pio_args is not None:
        args.pio_args = passthrough_pio_args

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.command == "detect":
        return run_detect(args)
    if args.command == "pio-hook":
        print(f"post:{get_pio_hook_path()}")
        return 0
    if args.command == "pio-init":
        try:
            dest = init_pio_project(Path(args.project_dir), filename=args.filename)
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(f"Wrote {dest}")
        print(f"Add to platformio.ini: extra_scripts = post:{args.filename}")
        return 0

    try:
        cfg, cfg_path = load_config(getattr(args, "config", None))
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if cfg_path is not None:
        logging.getLogger(__name__).debug("Loaded config from %s", cfg_path)

    if args.command == "pio":
        try:
            return run_pio_passthrough(args.pio_args, cfg=cfg)
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    handlers = {
        "agent": _cmd_agent,
        "proxy": _cmd_proxy,
        "devices": _cmd_devices,
        "status": _cmd_status,
        "flash": _cmd_flash,
        "monitor": _cmd_monitor,
    }
    coro = handlers[args.command](args, cfg)
    try:
        return asyncio.run(coro)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
