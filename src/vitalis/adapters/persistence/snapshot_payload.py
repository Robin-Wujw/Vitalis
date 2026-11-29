"""Lossless storage encoding for analysis snapshots, not a report format."""

from __future__ import annotations

import base64
import json
import zlib

from sqlalchemy.types import JSON, TypeDecorator


SNAPSHOT_ENCODING_KEY = "$vitalis_snapshot"
SNAPSHOT_ENCODING = "zlib-json-v1"
_BUFFER_BYTES = 64 * 1024
_MIN_COMPRESSED_INPUT_BYTES = 16 * 1024
_MAX_COMPRESSED_INPUT_BYTES = 64 * 1024 * 1024
_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def encode_snapshot_payload(payload):
    if not isinstance(payload, dict):
        return payload
    compressor = zlib.compressobj(level=3)
    buffer = bytearray()
    encoded = bytearray()
    size = 0
    for fragment in _ENCODER.iterencode(payload):
        piece = fragment.encode("utf-8")
        size += len(piece)
        if size > _MAX_COMPRESSED_INPUT_BYTES:
            return payload
        buffer.extend(piece)
        if len(buffer) >= _BUFFER_BYTES:
            encoded.extend(compressor.compress(buffer))
            buffer.clear()
    if size < _MIN_COMPRESSED_INPUT_BYTES:
        return payload
    encoded.extend(compressor.compress(buffer))
    encoded.extend(compressor.flush())
    if 4 * ((len(encoded) + 2) // 3) >= size:
        return payload
    envelope = {
        SNAPSHOT_ENCODING_KEY: SNAPSHOT_ENCODING,
        "json_bytes": size,
        "data": base64.b64encode(encoded).decode("ascii"),
    }
    features = payload.get("features")
    training = features.get("training") if isinstance(features, dict) else None
    running = training.get("running") if isinstance(training, dict) else None
    performance = running.get("performance") if isinstance(running, dict) else None
    if isinstance(performance, dict):
        envelope["features"] = {"training": {"running": {"performance": performance}}}
    return envelope if len(json.dumps(envelope)) < size else payload


def decode_snapshot_payload(stored):
    if not isinstance(stored, dict) or SNAPSHOT_ENCODING_KEY not in stored:
        return stored
    try:
        size = stored.get("json_bytes")
        if stored[SNAPSHOT_ENCODING_KEY] != SNAPSHOT_ENCODING or type(size) is not int or not 0 < size <= _MAX_COMPRESSED_INPUT_BYTES:
            raise ValueError
        compressor = zlib.decompressobj()
        decoded = compressor.decompress(base64.b64decode(stored["data"], validate=True), size + 1)
        if len(decoded) != size or not compressor.eof or compressor.unused_data:
            raise ValueError
        payload = json.loads(decoded)
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (ValueError, TypeError, KeyError, zlib.error):
        raise ValueError("invalid saved analysis snapshot encoding") from None


class SnapshotPayload(TypeDecorator):
    impl = JSON
    cache_ok = True

    def coerce_compared_value(self, op, value):
        return self.impl.coerce_compared_value(op, value)

    def process_bind_param(self, value, dialect):
        return encode_snapshot_payload(value)

    def process_result_value(self, value, dialect):
        return decode_snapshot_payload(value)
