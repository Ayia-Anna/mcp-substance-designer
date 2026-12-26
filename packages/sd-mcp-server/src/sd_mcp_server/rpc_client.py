from __future__ import annotations

import json
import logging
import socket
import threading
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .config import ServerConfig
from .protocol import (
    BRIDGE_PROTOCOL_VERSION,
    BridgeRPCError,
    ErrorCode,
    FramingError,
    is_loopback_host,
    recv_frame,
    send_frame,
)

logger = logging.getLogger("sd_mcp_server.rpc_client")

WRITE_RPC_METHODS = frozenset(
    {
        "workspace.create_package",
        "workspace.open_package",
        "workspace.save_package",
        "workspace.import_resource",
        "workspace.create_graph",
        "workspace.set_graph_properties",
        "graph.create_node",
        "graph.delete_nodes",
        "graph.connect_nodes",
        "graph.disconnect_nodes",
        "graph.set_node_parameters",
        "graph.apply_layout",
        "graph.manage_annotations",
        "graph.setup_pbr_outputs",
        "graph.build_batch",
        "graph.expose_parameter",
        "graph.edit_function_graph",
        "graph.manage_presets",
        "graph.generate_thumbnail",
        "graph.undo_redo",
        "export.bitmaps",
        "export.publish_sbsar",
        "developer.execute_python",
    }
)


@dataclass
class InstanceRecord:
    instance_id: str
    host: str
    port: int
    pid: int = 0
    designer_version: str = "unknown"
    qt_binding: str = "unknown"
    protocol_version: str = BRIDGE_PROTOCOL_VERSION


class _InstanceConnection:
    """Single authenticated loopback TCP connection to one Designer instance."""

    def __init__(self, record: InstanceRecord, auth_token: str, caller_id: str) -> None:
        self.record = record
        self._auth_token = auth_token
        self._caller_id = caller_id
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _ensure_connected_unlocked(self, timeout_sec: float) -> socket.socket:
        if self._sock is not None:
            return self._sock

        if not is_loopback_host(self.record.host):
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                f"Refusing to connect to non-loopback host {self.record.host!r}.",
            )

        sock = socket.create_connection((self.record.host, self.record.port), timeout=min(5.0, timeout_sec))
        sock.settimeout(timeout_sec)
        try:
            hello_id = f"hello_{uuid.uuid4().hex[:8]}"
            send_frame(
                sock,
                {
                    "jsonrpc": "2.0",
                    "id": hello_id,
                    "method": "bridge.hello",
                    "params": {
                        "protocol_version": BRIDGE_PROTOCOL_VERSION,
                        "instance_id": self.record.instance_id,
                        "caller_id": self._caller_id,
                        "auth_token": self._auth_token,
                    },
                },
            )
            resp = recv_frame(sock)
            if resp.get("id") != hello_id or resp.get("jsonrpc") != "2.0":
                raise FramingError("Mismatched handshake response")
            if "error" in resp:
                err = resp["error"]
                data = err.get("data") or {}
                raise BridgeRPCError(
                    int(err.get("code", ErrorCode.PERMISSION_DENIED)),
                    str(data.get("error_type", "PERMISSION_DENIED")),
                    str(err.get("message", "bridge.hello authentication failed")),
                    data=data,
                )
            res = resp.get("result") or {}
            if (
                res.get("instance_id") != self.record.instance_id
                or res.get("protocol_version") != BRIDGE_PROTOCOL_VERSION
            ):
                raise BridgeRPCError(
                    ErrorCode.STALE_TARGET,
                    "STALE_TARGET",
                    f"Port {self.record.port} now hosts instance '{res.get('instance_id')}', expected '{self.record.instance_id}'.",
                )
            self._sock = sock
            return sock
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_sec: float,
        is_write: bool,
    ) -> dict[str, Any]:
        req_id = f"req_{uuid.uuid4().hex[:10]}"
        envelope = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }

        with self._lock:
            attempts = 1 if is_write else 2
            last_exc: Optional[Exception] = None
            for attempt in range(attempts):
                try:
                    sock = self._ensure_connected_unlocked(timeout_sec)
                    sock.settimeout(timeout_sec)
                    send_frame(sock, envelope)
                    resp = recv_frame(sock)
                    if (
                        resp.get("id") != req_id
                        or resp.get("jsonrpc") != "2.0"
                        or ("error" in resp) == ("result" in resp)
                    ):
                        raise FramingError("Invalid or mismatched JSON-RPC response")
                    if "error" in resp:
                        err = resp["error"]
                        data = err.get("data") or {}
                        raise BridgeRPCError(
                            int(err.get("code", ErrorCode.INTERNAL_ERROR)),
                            str(data.get("error_type", "BRIDGE_ERROR")),
                            str(err.get("message", "Unknown bridge error")),
                            data=data,
                        )
                    result = resp.get("result")
                    return result if isinstance(result, dict) else {"value": result}
                except BridgeRPCError:
                    raise
                except (OSError, EOFError, FramingError, socket.timeout) as exc:
                    self._close_unlocked()
                    last_exc = exc
                    if is_write:
                        # Never auto-replay a write request after transport failure!
                        op_id = params.get("operation_id")
                        raise BridgeRPCError(
                            ErrorCode.OUTCOME_UNKNOWN,
                            "OUTCOME_UNKNOWN",
                            f"Connection dropped or timed out during write '{method}': {exc}",
                            data={
                                "instance_id": self.record.instance_id,
                                "operation_id": op_id,
                                "recovery": "unknown",
                                "suggestion": "Reconnect and call sd_get_operation_status with this instance_id and operation_id before retrying.",
                            },
                        ) from exc
                    if attempt + 1 >= attempts:
                        break

            raise BridgeRPCError(
                ErrorCode.MAIN_THREAD_TIMEOUT,
                "PLUGIN_UNREACHABLE",
                f"Unable to communicate with Substance Designer instance '{self.record.instance_id}': {last_exc}",
                data={"instance_id": self.record.instance_id},
            )


class BridgeClientManager:
    """Discovers registered Designer instances and manages authenticated TCP sessions."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.resources = ExitStack()
        self._lock = threading.Lock()
        self._connections: dict[str, _InstanceConnection] = {}

    @property
    def instances_file(self) -> Path:
        return self.config.state_dir / "instances.json"

    @property
    def tokens_dir(self) -> Path:
        return self.config.state_dir / "tokens"

    def _read_registered_records(self) -> list[InstanceRecord]:
        if not self.instances_file.exists():
            return []
        try:
            raw = json.loads(self.instances_file.read_text(encoding="utf-8"))
            items = raw.get("instances", {}) if isinstance(raw, dict) else {}
            if not isinstance(items, dict):
                return []
            records: list[InstanceRecord] = []
            for iid, rec in items.items():
                if not isinstance(rec, dict):
                    continue
                host = str(rec.get("host", ""))
                port = rec.get("port")
                pid = rec.get("pid", 0)
                if (
                    not is_loopback_host(host)
                    or type(port) is not int
                    or not 0 < port <= 65535
                    or type(pid) is not int
                    or rec.get("instance_id", iid) != iid
                ):
                    continue
                records.append(
                    InstanceRecord(
                        instance_id=str(rec.get("instance_id") or iid),
                        host=host,
                        port=port,
                        pid=pid,
                        designer_version=str(rec.get("designer_version", "unknown")),
                        qt_binding=str(rec.get("qt_binding", "unknown")),
                        protocol_version=str(rec.get("protocol_version", BRIDGE_PROTOCOL_VERSION)),
                    )
                )
            return records
        except (OSError, json.JSONDecodeError, ValueError):
            return []

    def _read_token(self, instance_id: str) -> Optional[str]:
        safe_id = "".join(ch for ch in instance_id if ch.isalnum() or ch in ("_", "-"))
        if safe_id != instance_id or not safe_id:
            return None
        token_path = self.tokens_dir / f"{safe_id}.token"
        try:
            tok = token_path.read_text(encoding="utf-8").strip()
            return tok if tok else None
        except OSError:
            return None

    def _get_or_create_conn(self, record: InstanceRecord) -> _InstanceConnection:
        token = self._read_token(record.instance_id)
        if not token:
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                f"No local auth token available for instance '{record.instance_id}'.",
                data={"instance_id": record.instance_id},
            )
        with self._lock:
            existing = self._connections.get(record.instance_id)
            if existing is not None and (
                existing.record.host == record.host and existing.record.port == record.port
            ):
                return existing
            if existing is not None:
                existing.close()
            conn = _InstanceConnection(record, token, self.config.caller_id)
            self._connections[record.instance_id] = conn
            return conn

    def list_instances(self) -> list[dict[str, Any]]:
        """Discover and actively probe registered instances. Never exposes auth tokens."""
        records = self._read_registered_records()
        out: list[dict[str, Any]] = []
        for rec in records:
            reachable = False
            probe_error: Optional[str] = None
            try:
                conn = self._get_or_create_conn(rec)
                conn.request("bridge.ping", {}, timeout_sec=2.0, is_write=False)
                reachable = True
            except Exception as exc:
                probe_error = str(exc)
                with self._lock:
                    old = self._connections.pop(rec.instance_id, None)
                    if old is not None:
                        old.close()
            entry: dict[str, Any] = {
                "instance_id": rec.instance_id,
                "host": rec.host,
                "port": rec.port,
                "designer_version": rec.designer_version,
                "qt_binding": rec.qt_binding,
                "protocol_version": rec.protocol_version,
                "reachable": reachable,
            }
            if not reachable and probe_error:
                entry["status_note"] = "Registered but currently unreachable"
            out.append(entry)
        return out

    def resolve_instance(self, instance_id: Optional[str]) -> InstanceRecord:
        records = self._read_registered_records()
        by_id = {r.instance_id: r for r in records}

        if instance_id is not None:
            rec = by_id.get(instance_id)
            if rec is None:
                raise BridgeRPCError(
                    ErrorCode.STALE_TARGET,
                    "STALE_TARGET",
                    f"Designer instance '{instance_id}' is not registered or offline.",
                    data={
                        "instance_id": instance_id,
                        "available_instances": [r.instance_id for r in records],
                        "suggestion": "Call sd_list_instances to discover live Substance Designer instances.",
                    },
                )
            return rec

        # Probe live instances when no explicit instance_id was provided.
        if len(records) == 1:
            return records[0]  # Authenticate on the actual call. No extra ping on every request.
        live_records: list[InstanceRecord] = []
        for rec in records:
            try:
                conn = self._get_or_create_conn(rec)
                conn.request("bridge.ping", {}, timeout_sec=2.0, is_write=False)
                live_records.append(rec)
            except Exception:
                continue

        if len(live_records) == 1:
            return live_records[0]

        if len(live_records) > 1:
            raise BridgeRPCError(
                ErrorCode.INSTANCE_REQUIRED,
                "INSTANCE_REQUIRED",
                "Multiple Substance Designer instances are running; pass an explicit 'instance_id'.",
                data={
                    "candidates": [
                        {
                            "instance_id": r.instance_id,
                            "designer_version": r.designer_version,
                            "port": r.port,
                        }
                        for r in live_records
                    ],
                    "suggestion": "Call sd_list_instances, pick the intended instance_id, and pass it explicitly.",
                },
            )

        raise BridgeRPCError(
            ErrorCode.MAIN_THREAD_TIMEOUT,
            "PLUGIN_OFFLINE",
            "No reachable Substance Designer MCP plugin instance was found.",
            data={
                "expected_state_dir": str(self.config.state_dir),
                "suggestion": "Start Substance 3D Designer and enable the sd_mcp_bridge plugin in Tools -> Plugin Manager.",
            },
        )

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        instance_id: Optional[str] = None,
        timeout_sec: Optional[float] = None,
    ) -> dict[str, Any]:
        rec = self.resolve_instance(instance_id)
        if method == "operation.status":
            # A long-running write holds its connection lock until it returns.
            token = self._read_token(rec.instance_id)
            if not token:
                raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Missing token")
            control = _InstanceConnection(rec, token, self.config.caller_id)
            try:
                return control.request(method, params, timeout_sec=timeout_sec or 3.0, is_write=False)
            finally:
                control.close()
        conn = self._get_or_create_conn(rec)
        eff_timeout = timeout_sec if timeout_sec is not None else self.config.rpc_timeout_sec
        is_write = method in WRITE_RPC_METHODS and not (
            method == "graph.manage_presets" and params.get("action") == "list"
        )
        call_params = dict(params)
        call_params.setdefault("timeout_ms", int(eff_timeout * 1000))
        # Give the plugin time to report a queued cancellation before the socket times out.
        result = conn.request(method, call_params, timeout_sec=eff_timeout + 1.0, is_write=is_write)
        if is_write:
            result.setdefault("operation_id", call_params.get("operation_id"))
        return result

    def close_all(self) -> None:
        self.resources.close()
        with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
        for c in conns:
            c.close()
