"""Tests for wire protocol encoding and decoding."""

import pytest

from micro_bridge.protocol import BinaryFrameType, decode_binary, decode_json, encode_binary, encode_json


def test_binary_roundtrip() -> None:
    payload = b"\x00\xff\xffhello\r\n"
    raw = encode_binary(BinaryFrameType.SERIAL_RX, 42, payload)
    frame = decode_binary(raw)
    assert frame.frame_type == BinaryFrameType.SERIAL_RX
    assert frame.stream_id == 42
    assert frame.payload == payload


def test_binary_invalid() -> None:
    with pytest.raises(ValueError, match="too short"):
        decode_binary(b"\x01\x02")
    with pytest.raises(ValueError, match="Unknown binary frame type"):
        decode_binary(b"\x7f\x00\x00\x00\x01abc")


def test_json_roundtrip_and_validation() -> None:
    encoded = encode_json("ping", ts=123.5)
    decoded = decode_json(encoded)
    assert decoded == {"type": "ping", "ts": 123.5}

    with pytest.raises(ValueError):
        decode_json('["not", "an", "object"]')
    with pytest.raises(ValueError):
        decode_json('{"missing": "type"}')
