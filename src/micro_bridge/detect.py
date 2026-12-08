"""Detect connected USB serial devices and generate micro-bridge flags/config."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from micro_bridge.config import write_device_config
from micro_bridge.serial_port import PortInfo, list_serial_ports


def build_agent_flags(port: PortInfo) -> list[str]:
    """Return the most stable cross-platform CLI flags for a detected port."""
    flags: list[str] = []
    if port.vid_pid:
        flags.extend(["--vid-pid", port.vid_pid])
        if port.serial_number:
            flags.extend(["--serial", port.serial_number])
    elif port.by_id:
        flags.extend(["--port", port.by_id])
    else:
        flags.extend(["--port", port.device])
    return flags


def format_port_record(port: PortInfo) -> dict[str, object]:
    """Serialize port metadata together with recommended agent flags."""
    flags = build_agent_flags(port)
    record = port.to_dict()
    record["agent_flags"] = " ".join(flags)
    return record


def add_detect_args(parser: argparse.ArgumentParser) -> None:
    """Attach shared detect flags to a parser or subparser."""
    parser.add_argument("--all", action="store_true", help="Include non-USB platform ports (e.g. /dev/ttyS*)")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument(
        "--flags-only",
        action="store_true",
        help="Print only the agent selector flags for the first match",
    )
    parser.add_argument(
        "--write",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Write/update [device] (and generate [auth].token if missing) in TOML config (default: --config path or micro-bridge.toml)",
    )


def run_detect(args: argparse.Namespace) -> int:
    """Execute USB serial detection using parsed CLI arguments."""
    ports = list_serial_ports()
    if not args.all:
        ports = [p for p in ports if p.vid is not None and p.pid is not None]

    if args.write is not None:
        if not ports:
            print("No USB serial devices found; config not written.", file=sys.stderr)
            return 1
        target = ports[0]
        dest_path = args.write or getattr(args, "config", None) or "micro-bridge.toml"
        written = write_device_config(
            target_path=Path(dest_path),
            vid_pid=target.vid_pid,
            serial_number=target.serial_number,
            port=target.by_id or target.device,
            desc=target.description,
        )
        print(f"Updated {written} with {target.device} ({' '.join(build_agent_flags(target))})")
        return 0

    if args.flags_only:
        if not ports:
            print("No USB serial devices found.", file=sys.stderr)
            return 1
        print(" ".join(build_agent_flags(ports[0])))
        return 0

    records = [format_port_record(p) for p in ports]
    if args.json:
        print(json.dumps(records, indent=2))
        return 0

    if not records:
        print("No USB serial devices found. Re-run with --all to inspect platform UARTs.")
        return 1

    for idx, rec in enumerate(records, start=1):
        print(f"[{idx}] {rec['device']}")
        print(f"    vid:pid:      {rec['vid_pid'] or '-'}")
        print(f"    serial:       {rec['serial_number'] or '-'}")
        print(f"    manufacturer: {rec['manufacturer'] or '-'}")
        print(f"    description:  {rec['description'] or '-'}")
        if rec.get("by_id"):
            print(f"    by-id:        {rec['by_id']}")
        print(f"    agent flags:  {rec['agent_flags']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="micro-bridge-detect",
        description="Extract USB serial VID:PID, serial number, and micro-bridge agent flags.",
    )
    add_detect_args(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_detect(args)


if __name__ == "__main__":
    raise SystemExit(main())
