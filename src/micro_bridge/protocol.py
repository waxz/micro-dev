"""Shared wire protocol definitions for micro-bridge."""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

PROTOCOL_VERSION = 1
MAX_CHUNK_BYTES = 32 * 1024  # Safe under Cloudflare WS frame/buffer limits
_BIN_HEADER = struct.Struct("!BI")  # 1-byte type + 4-byte unsigned stream/job ID


class BinaryFrameType(IntEnum):
    """Binary frame identifiers for high-throughput payloads."""

    SERIAL_RX = 0x01
    SERIAL_TX = 0x02
    FLASH_CHUNK = 0x03


@dataclass(frozen=True, slots=True)
class BinaryFrame:
    """Decoded binary WebSocket payload."""

    frame_type: BinaryFrameType
    stream_id: int
    payload: bytes


def encode_binary(frame_type: BinaryFrameType, stream_id: int, payload: bytes) -> bytes:
    """Encode a binary frame with a 5-byte big-endian header."""
    return _BIN_HEADER.pack(int(frame_type), stream_id & 0xFFFFFFFF) + payload


def decode_binary(data: bytes) -> BinaryFrame:
    """Decode a binary frame into its type, stream ID, and payload."""
    if len(data) < _BIN_HEADER.size:
        raise ValueError(f"Binary frame too short: {len(data)} bytes")
    raw_type, stream_id = _BIN_HEADER.unpack_from(data, 0)
    try:
        frame_type = BinaryFrameType(raw_type)
    except ValueError as exc:
        raise ValueError(f"Unknown binary frame type: {raw_type:#x}") from exc
    return BinaryFrame(frame_type=frame_type, stream_id=stream_id, payload=data[_BIN_HEADER.size :])


def encode_json(msg_type: str, **fields: Any) -> str:
    """Serialize a control/event message as compact JSON."""
    payload = {"type": msg_type, **fields}
    return json.dumps(payload, separators=(",", ":"))


def decode_json(text: str) -> dict[str, Any]:
    """Parse a JSON control/event message and validate its structure."""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        raise ValueError("Control message must be a JSON object with a string 'type'")
    return data
