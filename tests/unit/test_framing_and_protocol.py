from __future__ import annotations

import socket
import struct
import threading

import pytest

from sd_mcp_bridge.protocol import (
    FramingError,
    encode_frame,
    is_loopback_host,
    recv_frame,
    send_frame,
)


def _socket_pair() -> tuple[socket.socket, socket.socket]:
    return socket.socketpair()


def test_frame_roundtrip_and_coalesced_frames() -> None:
    s1, s2 = _socket_pair()
    try:
        p1 = {"jsonrpc": "2.0", "id": "1", "method": "bridge.ping", "params": {}}
        p2 = {"jsonrpc": "2.0", "id": "2", "method": "workspace.get_status", "params": {"a": [1, 2]}}
        # Send two frames concatenated in one syscall (sticky/coalesced frame test)
        s1.sendall(encode_frame(p1) + encode_frame(p2))
        assert recv_frame(s2) == p1
        assert recv_frame(s2) == p2
    finally:
        s1.close()
        s2.close()


def test_chunked_partial_reads() -> None:
    s1, s2 = _socket_pair()
    try:
        payload = {"jsonrpc": "2.0", "id": "chunk", "params": {"text": "你好 Substance!" * 50}}
        raw = encode_frame(payload)

        def sender() -> None:
            for idx in range(0, len(raw), 3):
                s1.sendall(raw[idx : idx + 3])

        t = threading.Thread(target=sender)
        t.start()
        assert recv_frame(s2) == payload
        t.join(timeout=2.0)
    finally:
        s1.close()
        s2.close()


def test_reject_zero_length_and_oversized_frame() -> None:
    s1, s2 = _socket_pair()
    try:
        s1.sendall(struct.pack(">I", 0))
        with pytest.raises(FramingError, match="zero-length"):
            recv_frame(s2)
    finally:
        s1.close()
        s2.close()

    s1, s2 = _socket_pair()
    try:
        # Claim 100 bytes with max_bytes=64; rejected before reading body.
        s1.sendall(struct.pack(">I", 100))
        with pytest.raises(FramingError, match="exceeds maximum"):
            recv_frame(s2, max_bytes=64)
    finally:
        s1.close()
        s2.close()


def test_reject_truncated_eof_mid_frame() -> None:
    s1, s2 = _socket_pair()
    try:
        raw = encode_frame({"jsonrpc": "2.0", "id": "eof"})
        s1.sendall(raw[:-3])
        s1.close()
        with pytest.raises(FramingError, match="Truncated frame"):
            recv_frame(s2)
    finally:
        s2.close()


def test_reject_excessive_nesting_depth() -> None:
    s1, s2 = _socket_pair()
    try:
        deep: dict = {}
        cur = deep
        for _ in range(40):
            nxt: dict = {}
            cur["a"] = nxt
            cur = nxt
        send_frame(s1, deep)
        with pytest.raises(FramingError, match="nesting exceeds"):
            recv_frame(s2, max_depth=32)
    finally:
        s1.close()
        s2.close()


def test_loopback_host_check() -> None:
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("::1")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("192.168.1.10")
