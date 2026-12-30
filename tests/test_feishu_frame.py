"""飞书长连接帧的编解码：线上字节、往返、未知字段原样带回、坏输入的报错。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters.feishu.frame import (  # noqa: E402
    CONTROL,
    DATA,
    HEADER_TYPE,
    TYPE_EVENT,
    TYPE_PING,
    Frame,
    FrameError,
    decode,
    encode,
)

# 字段 15 的变长整数 1，加字段 16 的四字节定长值。
_FOREIGN_FIELDS = bytes([0x78, 0x01, 0x85, 0x01, 0x01, 0x02, 0x03, 0x04])


def test_ping_frame_matches_the_wire_bytes() -> None:
    ping = Frame(method=CONTROL, service=33554678, headers=((HEADER_TYPE, TYPE_PING),))

    assert encode(ping).hex() == "0800100018f681801020002a0c0a0474797065120470696e67"


def test_required_numbers_are_written_even_when_zero() -> None:
    assert encode(Frame(method=CONTROL)) == bytes([0x08, 0, 0x10, 0, 0x18, 0, 0x20, 0])


def test_every_field_survives_a_round_trip() -> None:
    frame = Frame(
        method=DATA,
        service=7,
        seq_id=(1 << 64) - 1,
        log_id=5,
        headers=((HEADER_TYPE, TYPE_EVENT), ("trace_id", "链路-1")),
        payload_encoding="gzip",
        payload_type="json",
        payload='{"名字":"值"}'.encode("utf-8"),
        log_id_new="20261129",
    )

    assert decode(encode(frame)) == frame


def test_negative_service_round_trips_as_int32() -> None:
    frame = Frame(method=DATA, service=-7)

    assert decode(encode(frame)).service == -7


def test_absent_and_empty_optional_fields_stay_distinct() -> None:
    absent = decode(encode(Frame(method=DATA)))
    empty = decode(encode(Frame(method=DATA, payload=b"", payload_encoding="")))

    assert (absent.payload, absent.payload_encoding) == (None, None)
    assert (empty.payload, empty.payload_encoding) == (b"", "")


def test_unknown_fields_are_kept_and_written_back() -> None:
    known = Frame(method=DATA, payload=b"x")

    frame = decode(encode(known) + _FOREIGN_FIELDS)

    assert frame.unknown == _FOREIGN_FIELDS
    assert frame.payload == b"x"
    assert encode(frame) == encode(known) + _FOREIGN_FIELDS


def test_header_lookup_returns_the_default_when_missing() -> None:
    frame = Frame(method=DATA, headers=(("type", "event"),))

    assert frame.header("type") == "event"
    assert frame.header("sum", "1") == "1"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(bytes([0x08, 0x01]), id="no-method"),
        pytest.param(bytes([0x20, 0x80]), id="varint-cut-short"),
        pytest.param(bytes([0x20] + [0xFF] * 10 + [0x01]), id="varint-too-long"),
        pytest.param(bytes([0x20, 0x00, 0x42, 0x05, 0x61]), id="payload-cut-short"),
        pytest.param(bytes([0x20, 0x00, 0x45, 0x01]), id="fixed-cut-short"),
        pytest.param(bytes([0x20, 0x00, 0x43]), id="unsupported-wire-type"),
        pytest.param(bytes([0x20, 0x00, 0x32, 0x02, 0xFF, 0xFE]), id="text-not-utf8"),
    ],
)
def test_malformed_bytes_are_rejected(data: bytes) -> None:
    with pytest.raises(FrameError):
        decode(data)
