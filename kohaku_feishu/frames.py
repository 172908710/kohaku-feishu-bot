"""Hand-written protobuf wire-format codec for the Feishu long-connection protocol.

Implements just the two messages the Feishu WS gateway speaks — pbbp2.Header
and pbbp2.Frame — without a protobuf runtime. Field numbers and types come
from the descriptor in lark-oapi's ``pbbp2_pb2.py`` (``serialized_pb``):

    package pbbp2; syntax = "proto2";

    message Header {
      required string key   = 1;  // field 1, wire type 2 (length-delimited)
      required string value = 2;  // field 2, wire type 2
    }

    message Frame {
      required uint64 SeqID           = 1;  // wire type 0 (varint)
      required uint64 LogID           = 2;  // wire type 0
      required int32  service         = 3;  // wire type 0
      required int32  method          = 4;  // wire type 0
      repeated Header headers         = 5;  // wire type 2, [packed=false]
                                            //   (option gogoproto.nullable = false
                                            //    encoded as 0xc8 0xde 0x1f 0x00)
      optional string payload_encoding = 6; // wire type 2
      optional string payload_type     = 7; // wire type 2
      optional bytes payload           = 8; // wire type 2
      optional string LogIDNew         = 9; // wire type 2
    }

proto2 semantics implemented here:
- required fields are always emitted, even at default values; optional fields
  are only emitted when set (non-default), matching proto2 serialization.
- unknown fields are skipped, preserved nowhere (we never re-emit a decoded
  frame byte-for-byte; responses are built fresh).
- repeated ``headers`` is NOT packed (explicit "packed=false" in the source).
- uint64 is encoded unsigned; a negative int32 is cut to its 32-bit two's
  complement (5 bytes; protoc sign-extends it to 10, and the official decoder
  reads either). service/method are always >= 0 in practice.

Reference: pbbp2_pb2.py (larksuite/oapi-sdk-python, MIT).
"""

from __future__ import annotations

import dataclasses

from .errors import FrameError

__all__ = ["Frame", "Header", "decode_frame", "encode_frame", "encode_varint"]

_MASK32 = 0xFFFFFFFF
_MASK64 = 2**64 - 1


@dataclasses.dataclass
class Header:
    key: str = ""
    value: str = ""


@dataclasses.dataclass
class Frame:
    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: list[Header] = dataclasses.field(default_factory=list)
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def header(self, key: str) -> str:
        """Return the last header with this key, or raise FrameError."""
        found = None
        for h in self.headers:
            if h.key == key:
                found = h.value
        if found is None:
            raise FrameError(f"missing header: {key}")
        return found

    def header_or(self, key: str, default: str = "") -> str:
        for h in self.headers:
            if h.key == key:
                return h.value
        return default


# ---------------------------------------------------------------------------
# varint helpers
# ---------------------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise FrameError("varint cannot be negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Read one varint; wider than 64 bits is truncated like protobuf runtimes,
    more than 10 bytes is rejected."""
    result = 0
    shift = 0
    count = 0
    while True:
        if pos >= len(data):
            raise FrameError("varint truncated")
        byte = data[pos]
        pos += 1
        count += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result & _MASK64, pos
        if count >= 10:
            raise FrameError("varint too long")
        shift += 7


def _read_tag(data: bytes, pos: int) -> tuple[int, int, int]:
    key, pos = _read_varint(data, pos)
    field, wire = key >> 3, key & 0x7
    if field == 0:
        raise FrameError("field number 0 is invalid")
    return field, wire, pos


def _read_length_delimited(data: bytes, pos: int) -> tuple[bytes, int]:
    length, pos = _read_varint(data, pos)
    end = pos + length
    if end > len(data):
        raise FrameError("length-delimited field truncated")
    return data[pos:end], pos + length


def _decode_str(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise FrameError("string field is not valid utf-8") from e

# ---------------------------------------------------------------------------
# encoding
# ---------------------------------------------------------------------------


def _encode_string_field(field: int, value: str) -> bytes:
    raw = value.encode("utf-8")
    return encode_varint((field << 3) | 2) + encode_varint(len(raw)) + raw


def _encode_bytes_field(field: int, value: bytes) -> bytes:
    return encode_varint((field << 3) | 2) + encode_varint(len(value)) + value


def _encode_varint_field(field: int, value: int) -> bytes:
    if value < 0:
        raise FrameError("varint fields cannot be negative")
    return encode_varint((field << 3) | 0) + encode_varint(value)


def encode_frame(frame: Frame) -> bytes:
    out = bytearray()
    out += _encode_varint_field(1, frame.seq_id)
    out += _encode_varint_field(2, frame.log_id)
    out += _encode_varint_field(3, frame.service & _MASK32)
    out += _encode_varint_field(4, frame.method & _MASK32)
    for h in frame.headers:
        body = _encode_string_field(1, h.key) + _encode_string_field(2, h.value)
        out += encode_varint((5 << 3) | 2) + encode_varint(len(body)) + body
    # proto2 optional fields are only serialized when set (non-default).
    if frame.payload_encoding:
        out += _encode_string_field(6, frame.payload_encoding)
    if frame.payload_type:
        out += _encode_string_field(7, frame.payload_type)
    if frame.payload:
        out += _encode_bytes_field(8, frame.payload)
    if frame.log_id_new:
        out += _encode_string_field(9, frame.log_id_new)
    return bytes(out)


# ---------------------------------------------------------------------------
# decoding
# ---------------------------------------------------------------------------


def _skip(field_wire: int, data: bytes, pos: int) -> int:
    if field_wire == 0:
        _, pos = _read_varint(data, pos)
        return pos
    if field_wire == 2:
        _, pos = _read_length_delimited(data, pos)
        return pos
    if field_wire == 1:  # fixed64
        if pos + 8 > len(data):
            raise FrameError("fixed64 field truncated")
        return pos + 8
    if field_wire == 5:  # fixed32
        if pos + 4 > len(data):
            raise FrameError("fixed32 field truncated")
        return pos + 4
    raise FrameError(f"unsupported wire type {field_wire}")


def decode_frame(data: bytes) -> Frame:
    frame = Frame()
    pos = 0
    n = len(data)
    while pos < n:
        field, wire, pos = _read_tag(data, pos)
        if field == 1 and wire == 0:
            value, pos = _read_varint(data, pos)
            frame.seq_id = value
        elif field == 2 and wire == 0:
            value, pos = _read_varint(data, pos)
            frame.log_id = value
        elif field == 3 and wire == 0:
            value, pos = _read_varint(data, pos)
            # int32 stored in a 64-bit varint: wrap to 32 bits, then sign.
            value &= _MASK32
            if value >= 1 << 31:
                value -= 1 << 32
            frame.service = value
        elif field == 4 and wire == 0:
            value, pos = _read_varint(data, pos)
            value &= _MASK32
            if value >= 1 << 31:
                value -= 1 << 32
            frame.method = value
        elif field == 5 and wire == 2:
            body, pos = _read_length_delimited(data, pos)
            frame.headers.append(_decode_header(body))
        elif field == 6 and wire == 2:
            raw, pos = _read_length_delimited(data, pos)
            frame.payload_encoding = _decode_str(raw)
        elif field == 7 and wire == 2:
            raw, pos = _read_length_delimited(data, pos)
            frame.payload_type = _decode_str(raw)
        elif field == 8 and wire == 2:
            frame.payload, pos = _read_length_delimited(data, pos)
        elif field == 9 and wire == 2:
            raw, pos = _read_length_delimited(data, pos)
            frame.log_id_new = _decode_str(raw)
        else:
            pos = _skip(wire, data, pos)
    return frame


def _decode_header(body: bytes) -> Header:
    header = Header()
    pos = 0
    n = len(body)
    while pos < n:
        field, wire, pos = _read_tag(body, pos)
        if field == 1 and wire == 2:
            raw, pos = _read_length_delimited(body, pos)
            header.key = _decode_str(raw)
        elif field == 2 and wire == 2:
            raw, pos = _read_length_delimited(body, pos)
            header.value = _decode_str(raw)
        else:
            pos = _skip(wire, body, pos)
    return header
