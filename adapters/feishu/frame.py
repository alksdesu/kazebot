"""长连接上的帧：一条 WebSocket 二进制消息是一个 Frame，按 protobuf 线格式编解码。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator

CONTROL = 0
DATA = 1

HEADER_TYPE = "type"
HEADER_MESSAGE_ID = "message_id"
HEADER_SUM = "sum"
HEADER_SEQ = "seq"
HEADER_TRACE_ID = "trace_id"
HEADER_ELAPSED = "biz_rt"

TYPE_PING = "ping"
TYPE_PONG = "pong"
TYPE_EVENT = "event"
TYPE_CARD = "card"

_WIRE_VARINT = 0
_WIRE_FIXED64 = 1
_WIRE_BYTES = 2
_WIRE_FIXED32 = 5
_FIXED_WIDTH = {_WIRE_FIXED64: 8, _WIRE_FIXED32: 4}

_SEQ_ID = 1
_LOG_ID = 2
_SERVICE = 3
_METHOD = 4
_HEADERS = 5
_PAYLOAD_ENCODING = 6
_PAYLOAD_TYPE = 7
_PAYLOAD = 8
_LOG_ID_NEW = 9
_NUMBER_FIELDS = frozenset({_SEQ_ID, _LOG_ID, _SERVICE, _METHOD})
_BLOB_FIELDS = frozenset({_PAYLOAD_ENCODING, _PAYLOAD_TYPE, _PAYLOAD, _LOG_ID_NEW})

_HEADER_KEY = 1
_HEADER_VALUE = 2

_UINT64_MASK = (1 << 64) - 1
_VARINT_MAX_BYTES = 10


class FrameError(ValueError):
    """这段字节解不成一帧。"""


@dataclass(frozen=True)
class Frame:
    method: int
    service: int = 0
    seq_id: int = 0
    log_id: int = 0
    headers: tuple[tuple[str, str], ...] = ()
    payload_encoding: str | None = None
    payload_type: str | None = None
    payload: bytes | None = None
    log_id_new: str | None = None
    # 应答要把收到的帧原样带回去，不认识的字段也不能丢。
    unknown: bytes = b""

    def header(self, key: str, default: str = "") -> str:
        for name, value in self.headers:
            if name == key:
                return value
        return default


def _varint(value: int) -> bytes:
    # 负的 int32 在线上是 64 位补码。
    value &= _UINT64_MASK
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _number(number: int, value: int) -> bytes:
    return _varint((number << 3) | _WIRE_VARINT) + _varint(value)


def _blob(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | _WIRE_BYTES) + _varint(len(value)) + value


def _utf8(text: str | None) -> bytes | None:
    return None if text is None else text.encode("utf-8")


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    for index in range(_VARINT_MAX_BYTES):
        if offset >= len(data):
            raise FrameError("帧在变长整数中间被截断")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return result & _UINT64_MASK, offset
    raise FrameError("变长整数超过 10 个字节")


def _fields(data: bytes) -> Iterator[tuple[int, int | bytes | None, bytes]]:
    """逐个给出 (字段号, 值, 这个字段的原始字节)：变长整数给 int，长度定界给 bytes，定长的不解读给 None。"""
    offset = 0
    while offset < len(data):
        start = offset
        key, offset = _read_varint(data, offset)
        number, wire = key >> 3, key & 0x7
        value: int | bytes | None = None
        if wire == _WIRE_VARINT:
            value, offset = _read_varint(data, offset)
        elif wire == _WIRE_BYTES:
            length, offset = _read_varint(data, offset)
            value = data[offset:offset + length]
            offset += length
        elif wire in _FIXED_WIDTH:
            offset += _FIXED_WIDTH[wire]
        else:
            raise FrameError(f"字段 {number} 用了不支持的线类型 {wire}")
        if offset > len(data):
            raise FrameError(f"字段 {number} 的内容被截断")
        yield number, value, data[start:offset]


def _int32(raw: int) -> int:
    value = raw & 0xFFFFFFFF
    return value - (1 << 32) if value & 0x80000000 else value


def _text(number: int, raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise FrameError(f"字段 {number} 不是合法的 UTF-8") from error


def _decode_header(raw: bytes) -> tuple[str, str]:
    pair = {_HEADER_KEY: "", _HEADER_VALUE: ""}
    for number, value, _ in _fields(raw):
        if number in pair and isinstance(value, bytes):
            pair[number] = _text(number, value)
    return pair[_HEADER_KEY], pair[_HEADER_VALUE]


def encode(frame: Frame) -> bytes:
    parts = [
        _number(_SEQ_ID, frame.seq_id),
        _number(_LOG_ID, frame.log_id),
        _number(_SERVICE, frame.service),
        _number(_METHOD, frame.method),
    ]
    for key, value in frame.headers:
        parts.append(_blob(_HEADERS, _blob(_HEADER_KEY, key.encode("utf-8")) + _blob(_HEADER_VALUE, value.encode("utf-8"))))
    optional = (
        (_PAYLOAD_ENCODING, _utf8(frame.payload_encoding)),
        (_PAYLOAD_TYPE, _utf8(frame.payload_type)),
        (_PAYLOAD, frame.payload),
        (_LOG_ID_NEW, _utf8(frame.log_id_new)),
    )
    parts.extend(_blob(number, value) for number, value in optional if value is not None)
    parts.append(frame.unknown)
    return b"".join(parts)


def decode(data: bytes) -> Frame:
    numbers: dict[int, int] = {}
    blobs: dict[int, bytes] = {}
    headers: list[tuple[str, str]] = []
    unknown = bytearray()
    for number, value, raw in _fields(data):
        if isinstance(value, int) and number in _NUMBER_FIELDS:
            numbers[number] = value
        elif isinstance(value, bytes) and number == _HEADERS:
            headers.append(_decode_header(value))
        elif isinstance(value, bytes) and number in _BLOB_FIELDS:
            blobs[number] = value
        else:
            unknown += raw
    if _METHOD not in numbers:
        raise FrameError("帧里没有 method")

    def text(number: int) -> str | None:
        return _text(number, blobs[number]) if number in blobs else None

    return Frame(
        method=_int32(numbers[_METHOD]),
        service=_int32(numbers.get(_SERVICE, 0)),
        seq_id=numbers.get(_SEQ_ID, 0),
        log_id=numbers.get(_LOG_ID, 0),
        headers=tuple(headers),
        payload_encoding=text(_PAYLOAD_ENCODING),
        payload_type=text(_PAYLOAD_TYPE),
        payload=blobs.get(_PAYLOAD),
        log_id_new=text(_LOG_ID_NEW),
        unknown=bytes(unknown),
    )
