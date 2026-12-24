from __future__ import annotations

import json
import math
import socket
import struct
import threading
from typing import Any, Optional

BRIDGE_PROTOCOL_VERSION = "1.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9877
MAX_FRAME_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_JSON_DEPTH = 32
HEADER_STRUCT = struct.Struct(">I")


class ErrorCode:
    # Standard JSON-RPC 2.0
    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603

    # Substance Designer MCP Bridge domain errors (DESIGN.md Section 4.3)
    NO_ACTIVE_GRAPH = -32001
    NODE_DEFINITION_NOT_FOUND = -32002
    PROPERTY_NOT_FOUND = -32003
    PIN_TYPE_MISMATCH = -32004
    TYPE_CONVERSION_ERROR = -32005
    COMPUTE_FAILED = -32006
    MAIN_THREAD_TIMEOUT = -32007
    PERMISSION_DENIED = -32008
    STALE_TARGET = -32009
    OUTCOME_UNKNOWN = -32010
    RECOVERY_INCOMPLETE = -32011
    BUSY = -32012
    INSTANCE_REQUIRED = -32013
    UNSUPPORTED_CAPABILITY = -32014
    PREVIEW_UNAVAILABLE = -32015
    FUNCTION_ONLY = -32016
    OPERATION_ID_CONFLICT = -32017


class FramingError(Exception):
    """Raised when a length-prefixed TCP frame is malformed or truncated."""


class BridgeRPCError(Exception):
    """Structured domain error serialized into a JSON-RPC 2.0 error object."""

    def __init__(
        self,
        code: int,
        error_type: str,
        message: str,
        data: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.error_type = error_type
        self.message = message
        self.data = dict(data or {})
        self.data.setdefault("error_type", error_type)

    def to_rpc_error(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "data": self.data,
        }


def _check_depth(obj: Any, max_depth: int, depth: int = 0) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise FramingError("Non-finite JSON number")
    if depth > max_depth:
        raise FramingError(f"JSON nesting exceeds maximum depth of {max_depth}")
    if isinstance(obj, dict):
        for v in obj.values():
            _check_depth(v, max_depth, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _check_depth(item, max_depth, depth + 1)


def encode_frame(payload: dict[str, Any], max_bytes: int = MAX_FRAME_BYTES) -> bytes:
    try:
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise FramingError(f"Invalid JSON value: {exc}") from exc
    length = len(raw)
    if length == 0:
        raise FramingError("Cannot encode empty payload")
    if length > max_bytes:
        raise FramingError(f"Encoded payload ({length} bytes) exceeds limit ({max_bytes} bytes)")
    return HEADER_STRUCT.pack(length) + raw


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            if len(buf) == 0:
                raise EOFError("Peer closed connection cleanly")
            raise FramingError(f"Truncated frame: expected {n} bytes, got {len(buf)} before EOF")
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(
    sock: socket.socket,
    max_bytes: int = MAX_FRAME_BYTES,
    max_depth: int = MAX_JSON_DEPTH,
) -> dict[str, Any]:
    header = _recv_exact(sock, HEADER_STRUCT.size)
    (length,) = HEADER_STRUCT.unpack(header)
    if length == 0:
        raise FramingError("Received zero-length frame")
    if length > max_bytes:
        raise FramingError(f"Frame length {length} exceeds maximum allowed {max_bytes}")
    raw = _recv_exact(sock, length)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise FramingError(f"Invalid UTF-8 JSON payload: {exc}") from exc
    if not isinstance(obj, dict):
        raise FramingError("JSON-RPC frame root must be an object")
    _check_depth(obj, max_depth=max_depth)
    return obj


def send_frame(
    sock: socket.socket,
    payload: dict[str, Any],
    send_lock: Optional[threading.Lock] = None,
    max_bytes: int = MAX_FRAME_BYTES,
) -> None:
    frame = encode_frame(payload, max_bytes=max_bytes)
    if send_lock is not None:
        with send_lock:
            sock.sendall(frame)
    else:
        sock.sendall(frame)


def is_loopback_host(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")
