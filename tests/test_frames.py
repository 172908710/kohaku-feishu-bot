"""Round-trip tests for frames.py against the real protobuf runtime.

The samples built with google.protobuf follow the pbbp2.proto field layout
from the official SDK's pbbp2_pb2.py — the same numbers/types the hand-written codec
implements. protobuf is a test-only dependency; the runtime codec is hand
written.
"""

from __future__ import annotations

import pytest
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from kohaku_feishu.errors import FrameError
from kohaku_feishu.frames import (
    Frame,
    Header,
    decode_frame,
    encode_frame,
    encode_varint,
)

_HEADER_PROTO = """
syntax = "proto2";
package pbbp2;
message Header {
  required string key = 1;
  required string value = 2;
}
"""

_FRAME_PROTO = """
syntax = "proto2";
package pbbp2;
import "header.proto";
message Frame {
  required uint64 SeqID = 1;
  required uint64 LogID = 2;
  required int32 service = 3;
  required int32 method = 4;
  repeated Header headers = 5;
  optional string payload_encoding = 6;
  optional string payload_type = 7;
  optional bytes payload = 8;
  optional string LogIDNew = 9;
}
"""


def _make_pool():
    pool = descriptor_pool.DescriptorPool()
    header_fd = descriptor_pb2.FileDescriptorProto()
    header_fd.name = "header.proto"
    header_fd.package = "pbbp2"
    header_fd.syntax = "proto2"
    msg = header_fd.message_type.add()
    msg.name = "Header"
    for fname, fnum in (("key", 1), ("value", 2)):
        f = msg.field.add()
        f.name = fname
        f.number = fnum
        f.label = 2  # LABEL_REQUIRED
        f.type = 9  # TYPE_STRING
    pool.Add(header_fd)

    frame_fd = descriptor_pb2.FileDescriptorProto()
    frame_fd.name = "frame.proto"
    frame_fd.package = "pbbp2"
    frame_fd.syntax = "proto2"
    frame_fd.dependency.append("header.proto")
    fmsg = frame_fd.message_type.add()
    fmsg.name = "Frame"
    spec = [
        ("SeqID", 1, 4, 2),  # TYPE_UINT64
        ("LogID", 2, 4, 2),
        ("service", 3, 5, 2),  # TYPE_INT32
        ("method", 4, 5, 2),
        ("headers", 5, 11, 3),  # TYPE_MESSAGE, repeated
        ("payload_encoding", 6, 9, 1),
        ("payload_type", 7, 9, 1),
        ("payload", 8, 12, 1),  # TYPE_BYTES
        ("LogIDNew", 9, 9, 1),
    ]
    for fname, fnum, ftype, flabel in spec:
        f = fmsg.field.add()
        f.name = fname
        f.number = fnum
        f.type = ftype
        f.label = flabel
        if ftype == 11:
            f.type_name = ".pbbp2.Header"
    pool.Add(frame_fd)
    return pool


_POOL = _make_pool()
_PbHeader = message_factory.GetMessageClass(_POOL.FindMessageTypeByName("pbbp2.Header"))
_PbFrame = message_factory.GetMessageClass(_POOL.FindMessageTypeByName("pbbp2.Frame"))


def _pb_frame(**kwargs) -> bytes:
    """Build the reference bytes with the real protobuf runtime."""
    msg = _PbFrame()
    for key, value in kwargs.items():
        if key == "headers":
            for hkey, hvalue in value:
                h = msg.headers.add()
                h.key = hkey
                h.value = hvalue
        elif key == "payload":
            msg.payload = value
        else:
            setattr(msg, key, value)
    return msg.SerializeToString()


class TestRoundTrip:
    def test_minimal_frame_matches_protobuf(self):
        ref = _pb_frame(SeqID=7, LogID=9, service=0, method=1)
        ours = Frame(seq_id=7, log_id=9, service=0, method=1)
        assert decode_frame(ref) == ours
        assert encode_frame(ours) == ref

    def test_full_frame_matches_protobuf(self):
        ref = _pb_frame(
            SeqID=123,
            LogID=456,
            service=100,
            method=0,
            headers=[
                ("type", "event"),
                ("message_id", "mid-1"),
                ("sum", "2"),
                ("seq", "0"),
                ("trace_id", "tid-ä"),
            ],
            payload_encoding="raw",
            payload_type="event",
            payload=b'{"a": 1}',
            LogIDNew="log-new",
        )
        ours = Frame(
            seq_id=123,
            log_id=456,
            service=100,
            method=0,
            headers=[
                Header("type", "event"),
                Header("message_id", "mid-1"),
                Header("sum", "2"),
                Header("seq", "0"),
                Header("trace_id", "tid-ä"),
            ],
            payload_encoding="raw",
            payload_type="event",
            payload=b'{"a": 1}',
            log_id_new="log-new",
        )
        assert decode_frame(ref) == ours
        assert encode_frame(ours) == ref

    def test_large_varints(self):
        for value in (0, 1, 127, 128, 300, 2**31, 2**63, 2**64 - 1):
            ref = _pb_frame(SeqID=value, LogID=0, service=0, method=0)
            ours = Frame(seq_id=value)
            assert decode_frame(ref) == ours
            assert encode_frame(ours) == ref

    def test_empty_string_payload_round_trip(self):
        # proto2: optional fields with default values are simply not emitted,
        # so we only compare decode (unset == empty here).
        ref = _pb_frame(SeqID=1, LogID=1, service=1, method=1)
        ours = Frame(seq_id=1, log_id=1, service=1, method=1)
        assert decode_frame(ref) == ours
        assert decode_frame(encode_frame(ours)) == ours

    def test_decode_unset_optional_fields(self):
        ref = _pb_frame(SeqID=5, LogID=6, service=7, method=8)
        frame = decode_frame(ref)
        assert frame.payload == b""
        assert frame.payload_encoding == ""
        assert frame.headers == []

    def test_unicode_header_values(self):
        ref = _pb_frame(
            SeqID=1,
            LogID=1,
            service=1,
            method=1,
            headers=[("message_id", "消息-#1"), ("trace_id", "追踪")],
        )
        frame = decode_frame(ref)
        assert frame.header("message_id") == "消息-#1"
        assert frame.header("trace_id") == "追踪"
        assert encode_frame(frame) == ref

    def test_header_lookup_missing_raises(self):
        frame = Frame()
        with pytest.raises(FrameError):
            frame.header("type")
        assert frame.header_or("type") == ""
        assert frame.header_or("type", "d") == "d"

    def test_duplicate_header_takes_last(self):
        ref = _pb_frame(
            SeqID=1,
            LogID=1,
            service=1,
            method=1,
            headers=[("type", "event"), ("type", "card")],
        )
        assert decode_frame(ref).header("type") == "card"


class TestMalformedInput:
    def test_empty_bytes_ok(self):
        frame = decode_frame(b"")
        assert frame == Frame()

    def test_non_utf8_string_field_raises_frame_error(self):
        # payload_encoding (field 6) with invalid UTF-8 bytes must raise
        # FrameError, not UnicodeDecodeError.
        with pytest.raises(FrameError):
            decode_frame(b"\x32\x02\xff\xfe")

    def test_non_utf8_header_key_raises_frame_error(self):
        inner = b"\x0a\x02\xff\xfe\x12\x01v"
        data = bytes([5 << 3 | 2, len(inner)]) + inner
        with pytest.raises(FrameError):
            decode_frame(data)

    def test_truncated_varint(self):
        with pytest.raises(FrameError):
            decode_frame(b"\x08\xff")

    def test_truncated_length_delimited(self):
        with pytest.raises(FrameError):
            decode_frame(b"\x32\x05ab")

    def test_truncated_payload(self):
        with pytest.raises(FrameError):
            decode_frame(b"\x42\x10short")

    def test_truncated_header_body(self):
        with pytest.raises(FrameError):
            decode_frame(b"\x2a\x04\x0a\x02a")

    def test_varint_too_long(self):
        with pytest.raises(FrameError):
            decode_frame(b"\x08" + b"\xff" * 11 + b"\x01")

    def test_field_number_zero_rejected(self):
        # tag 0x00 decodes to field 0, wire 0 — invalid per protobuf.
        with pytest.raises(FrameError):
            decode_frame(b"\x00\x01")

    def test_int32_negative_10_byte_varint(self):
        # proto2 encodes int32 -3 as a 10-byte sign-extended varint; the
        # decoder must land on -3, not a huge positive number.
        ref = _pb_frame(SeqID=1, LogID=1, service=-3, method=0)
        frame = decode_frame(ref)
        assert frame.service == -3
        ref2 = _pb_frame(SeqID=1, LogID=1, service=1, method=-3)
        assert decode_frame(ref2).method == -3

    def test_uint64_overflow_truncated_to_64_bits(self):
        # A 10-byte varint can exceed 2**64; must truncate like protobuf does,
        # never raise or wrap to garbage.
        big = (1 << 64) + 5  # 10-byte varint
        from kohaku_feishu.frames import encode_varint

        data = b"\x08" + encode_varint(big) + b"\x10\x01"
        frame = decode_frame(data)
        assert frame.seq_id == big & (2**64 - 1)

    def test_garbage_wire_type(self):
        # wire type 6/7 do not exist
        with pytest.raises(FrameError):
            decode_frame(b"\x0c")

    def test_bad_utf8_header(self):
        with pytest.raises(FrameError):
            decode_frame(b"\x32\x06\x0a\x02\xff\xfe")

    def test_random_bytes_only_frame_or_frame_error(self):
        # Deterministic fuzz bytes via a tiny LCG (reproducible failures,
        # and no `random` module so S311 stays silent).
        state = 20261222

        def rand_bytes(n: int) -> bytes:
            nonlocal state
            out = bytearray()
            for _ in range(n):
                state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
                out.append((state >> 33) & 0xFF)
            return bytes(out)

        for _ in range(1000):
            length = (state >> 40) % 64
            blob = rand_bytes(length)
            try:
                frame = decode_frame(blob)
                assert isinstance(frame, Frame)
            except FrameError:
                pass
            except Exception as e:
                pytest.fail(f"decode_frame leaked {type(e).__name__}: {e!r}")


class TestUnknownFields:
    def test_unknown_varint_field_skipped(self):
        # field 15 (unregistered) varint
        data = bytes([15 << 3 | 0, 42]) + _pb_frame(SeqID=1, LogID=1, service=1, method=1)
        frame = decode_frame(data)
        assert frame.seq_id == 1

    def test_unknown_length_delimited_field_skipped(self):
        body = b"\x7a\x03abc"  # field 15, wire 2
        data = body + _pb_frame(SeqID=1, LogID=1, service=1, method=1)
        frame = decode_frame(data)
        assert frame.seq_id == 1

    def test_unknown_fixed32_field_skipped(self):
        data = b"\x8d\x01\x01\x02\x03\x04" + _pb_frame(SeqID=1, LogID=1, service=1, method=1)
        assert decode_frame(data).seq_id == 1

    def test_unknown_fixed64_field_skipped(self):
        data = b"\x89\x01" + bytes(range(8)) + _pb_frame(SeqID=1, LogID=1, service=1, method=1)
        assert decode_frame(data).seq_id == 1

    def test_wrong_wire_type_for_known_field_skipped(self):
        # field 1 (SeqID) but wire type 2 instead of 0
        data = b"\x0a\x02hi" + _pb_frame(SeqID=1, LogID=1, service=1, method=1)
        frame = decode_frame(data)
        # First occurrence is skipped, later real one wins.
        assert frame.seq_id == 1

    def test_unknown_field_inside_header_skipped(self):
        data = (
            bytes([5 << 3 | 2, len(_pb_header_bytes := _pb_header("type", "event"))])
            + _pb_header_bytes
        )
        frame = decode_frame(data)
        assert frame.header("type") == "event"
        # Unknown field inside header: build manually.
        inner = _pb_header("type", "event") + b"\x1a\x02xx"
        data2 = bytes([5 << 3 | 2, len(inner)]) + inner
        frame2 = decode_frame(data2)
        assert frame2.header("type") == "event"


def _pb_header(key: str, value: str) -> bytes:
    msg = _PbHeader()
    msg.key = key
    msg.value = value
    return msg.SerializeToString()


class TestEncodeVarint:
    def test_basics(self):
        assert encode_varint(0) == b"\x00"
        assert encode_varint(1) == b"\x01"
        assert encode_varint(127) == b"\x7f"
        assert encode_varint(128) == b"\x80\x01"
        assert encode_varint(300) == b"\xac\x02"

    def test_negative_rejected(self):
        with pytest.raises(FrameError):
            encode_varint(-1)

    def test_10_byte_values_round_trip(self):
        for value in (2**63, 2**64 - 1):
            data = b"\x08" + encode_varint(value) + b"\x10\x01"
            assert decode_frame(data).seq_id == value
