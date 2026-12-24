from __future__ import annotations

import hmac
import socket
import select
import threading
import time
from typing import Any, Callable, Optional, Set

from .instances import InstanceRegistry
from .main_dispatcher import MainThreadDispatcher
from .operations import OperationStore
from .protocol import (
    BRIDGE_PROTOCOL_VERSION,
    DEFAULT_HOST,
    DEFAULT_PORT,
    BridgeRPCError,
    ErrorCode,
    FramingError,
    is_loopback_host,
    recv_frame,
    send_frame,
)

# Methods that mutate Designer state and require operation_id idempotency tracking.
WRITE_METHODS: Set[str] = {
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


class PluginRPCServer:
    """Loopback TCP JSON-RPC 2.0 server running in a background thread."""

    def __init__(
        self,
        dispatcher: MainThreadDispatcher,
        *,
        instance_id: str,
        auth_token: str,
        operation_store: OperationStore,
        registry: Optional[InstanceRegistry] = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        designer_version: str = "unknown",
        qt_binding: str = "none",
        max_connections: int = 16,
        socket_timeout: float = 60.0,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        if not is_loopback_host(host):
            raise ValueError(f"PluginRPCServer only permits loopback hosts, got {host!r}")
        self.dispatcher = dispatcher
        self.instance_id = instance_id
        self._auth_token = auth_token
        self.operation_store = operation_store
        self.registry = registry
        self.host = host
        self.port = port
        self.designer_version = designer_version
        self.qt_binding = qt_binding
        self.max_connections = max_connections
        self.socket_timeout = socket_timeout
        self._on_log = on_log

        self._server_sock: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._clients_lock = threading.Lock()
        self._client_sockets: set[socket.socket] = set()
        self._client_threads: set[threading.Thread] = set()

    @property
    def bound_port(self) -> int:
        if self._server_sock is not None:
            return int(self._server_sock.getsockname()[1])
        return self.port

    def start(self) -> int:
        family = socket.AF_INET6 if self.host == "::1" else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((self.host, self.port))
        except OSError:
            sock.close()
            raise
        sock.listen(self.max_connections)
        sock.settimeout(0.5)
        self._server_sock = sock
        self.port = int(sock.getsockname()[1])

        if self.registry is not None:
            self.registry.register(
                instance_id=self.instance_id,
                auth_token=self._auth_token,
                host=self.host,
                port=self.port,
                designer_version=self.designer_version,
                qt_binding=self.qt_binding,
            )

        self._stop_event.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="sd-mcp-rpc-accept",
            daemon=True,
        )
        self._accept_thread.start()
        self._log(f"Listening on {self.host}:{self.port} (instance={self.instance_id})")
        return self.port

    def stop(self) -> None:
        self._stop_event.set()
        srv = self._server_sock
        self._server_sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass

        with self._clients_lock:
            sockets = list(self._client_sockets)
        for conn in sockets:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

        if self._accept_thread is not None and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=2.0)

        with self._clients_lock:
            threads = list(self._client_threads)
        deadline = time.monotonic() + 1.0
        for t in threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=max(0, deadline - time.monotonic()))
        if self.registry is not None:
            self.registry.unregister(self.instance_id)
        self._log("RPC server stopped")

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            srv = self._server_sock
            if srv is None:
                break
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            with self._clients_lock:
                if self._stop_event.is_set() or len(self._client_sockets) >= self.max_connections:
                    conn.close()
                    continue
                self._client_sockets.add(conn)

            t = threading.Thread(
                target=self._handle_client,
                args=(conn, addr),
                name=f"sd-mcp-client-{addr[1]}",
                daemon=True,
            )
            with self._clients_lock:
                self._client_threads.add(t)
            t.start()

    def _handle_client(self, conn: socket.socket, addr: Any) -> None:
        send_lock = threading.Lock()
        authenticated = False
        caller_id: Optional[str] = None
        try:
            conn.settimeout(self.socket_timeout)
            while not self._stop_event.is_set():
                try:
                    # Idle authenticated sockets can wait, but never resume a half-read frame.
                    if authenticated and not select.select([conn], [], [], self.socket_timeout)[0]:
                        continue
                    req = recv_frame(conn)
                except (socket.timeout, ValueError):
                    break
                except (EOFError, OSError):
                    break
                except FramingError as exc:
                    self._safe_send_error(
                        conn,
                        send_lock,
                        None,
                        BridgeRPCError(ErrorCode.PARSE_ERROR, "PARSE_ERROR", str(exc)),
                    )
                    break

                req_id = req.get("id")
                method = req.get("method")
                params = req.get("params", {})

                if (
                    req.get("jsonrpc") != "2.0"
                    or not isinstance(method, str)
                    or not isinstance(params, dict)
                    or type(req_id) not in (int, str)
                ):
                    self._safe_send_error(
                        conn,
                        send_lock,
                        req_id,
                        BridgeRPCError(
                            ErrorCode.INVALID_REQUEST,
                            "INVALID_REQUEST",
                            "Malformed JSON-RPC 2.0 request envelope.",
                        ),
                    )
                    continue

                if not authenticated:
                    if method != "bridge.hello":
                        self._safe_send_error(
                            conn,
                            send_lock,
                            req_id,
                            BridgeRPCError(
                                ErrorCode.PERMISSION_DENIED,
                                "PERMISSION_DENIED",
                                "First frame must authenticate via 'bridge.hello'.",
                            ),
                        )
                        break
                    try:
                        hello_result, caller_id = self._handle_hello(params)
                        authenticated = True
                        send_frame(
                            conn,
                            {"jsonrpc": "2.0", "id": req_id, "result": hello_result},
                            send_lock=send_lock,
                        )
                    except BridgeRPCError as err:
                        self._safe_send_error(conn, send_lock, req_id, err)
                        break
                    continue

                assert caller_id is not None
                response = self._process_authenticated_request(req_id, method, params, caller_id)
                try:
                    send_frame(conn, response, send_lock=send_lock)
                except (OSError, FramingError):
                    break
        except (OSError, FramingError):
            pass
        finally:
            with self._clients_lock:
                self._client_sockets.discard(conn)
                self._client_threads.discard(threading.current_thread())
            try:
                conn.close()
            except OSError:
                pass

    def _handle_hello(self, params: dict[str, Any]) -> tuple[dict[str, Any], str]:
        proto = params.get("protocol_version")
        target_instance = params.get("instance_id")
        token = params.get("auth_token")
        caller_id = params.get("caller_id")

        if proto != BRIDGE_PROTOCOL_VERSION:
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                f"Unsupported bridge protocol version {proto!r}; expected {BRIDGE_PROTOCOL_VERSION!r}.",
            )
        if target_instance != self.instance_id:
            raise BridgeRPCError(
                ErrorCode.STALE_TARGET,
                "STALE_TARGET",
                f"Connected to instance '{self.instance_id}', not requested '{target_instance}'.",
            )
        if (
            not isinstance(token, str)
            or not token.isascii()
            or not hmac.compare_digest(token, self._auth_token)
        ):
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                "Invalid bridge authentication token.",
            )
        if not isinstance(caller_id, str) or not caller_id.strip():
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "bridge.hello requires a non-empty 'caller_id'.",
            )

        return (
            {
                "protocol_version": BRIDGE_PROTOCOL_VERSION,
                "instance_id": self.instance_id,
                "designer_version": self.designer_version,
                "qt_binding": self.qt_binding,
            },
            caller_id.strip(),
        )

    def _process_authenticated_request(
        self,
        req_id: Any,
        method: str,
        params: dict[str, Any],
        caller_id: str,
    ) -> dict[str, Any]:
        t0 = time.monotonic()

        # Thread-safe control methods bypass the GUI queue so they never block.
        if method == "bridge.ping":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "ok": True,
                    "instance_id": self.instance_id,
                    "timestamp": time.time(),
                },
            }

        if method == "operation.status":
            op_id = params.get("operation_id")
            if not isinstance(op_id, str) or not op_id.strip():
                return self._error_response(
                    req_id,
                    BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "INVALID_PARAMS",
                        "operation.status requires a non-empty 'operation_id'.",
                    ),
                )
            status = self.operation_store.get_status(caller_id, op_id.strip())
            return {"jsonrpc": "2.0", "id": req_id, "result": status}

        timeout_ms = params.get("timeout_ms", 30000)
        try:
            timeout_sec = max(0.05, min(300.0, float(timeout_ms) / 1000.0))
        except (TypeError, ValueError, OverflowError):
            timeout_sec = 30.0

        is_write = method in WRITE_METHODS and not (
            method == "graph.manage_presets" and params.get("action") == "list"
        )
        operation_id = params.get("operation_id")

        if is_write:
            try:
                rec, is_new = self.operation_store.register_or_get(
                    caller_id=caller_id,
                    operation_id=operation_id,
                    method=method,
                    params=params,
                )
            except BridgeRPCError as err:
                return self._error_response(req_id, err)

            if not is_new:
                if rec.status == "succeeded" and rec.result is not None:
                    return {"jsonrpc": "2.0", "id": req_id, "result": rec.result}
                if rec.status in ("failed", "cancelled") and rec.error is not None:
                    return {"jsonrpc": "2.0", "id": req_id, "error": rec.error}
                return self._error_response(
                    req_id,
                    BridgeRPCError(
                        ErrorCode.OUTCOME_UNKNOWN,
                        "OUTCOME_UNKNOWN",
                        f"Operation '{operation_id}' is currently '{rec.status}'.",
                        data={"operation_id": operation_id, "status": rec.status},
                    ),
                )

        def _on_started() -> None:
            if is_write and operation_id:
                self.operation_store.mark_running(caller_id, operation_id)

        def _on_completed(res: dict[str, Any]) -> None:
            if is_write and operation_id:
                self.operation_store.mark_succeeded(caller_id, operation_id, res)

        def _on_failed(exc: Exception) -> None:
            if is_write and operation_id:
                rpc_err = (
                    exc.to_rpc_error()
                    if isinstance(exc, BridgeRPCError)
                    else BridgeRPCError(
                        ErrorCode.INTERNAL_ERROR,
                        "INTERNAL_ERROR",
                        str(exc),
                    ).to_rpc_error()
                )
                self.operation_store.mark_failed(caller_id, operation_id, rpc_err)

        def _on_cancelled(reason: str) -> None:
            if is_write and operation_id:
                self.operation_store.mark_cancelled(caller_id, operation_id, reason)

        try:
            result = self.dispatcher.invoke_sync(
                method,
                params,
                timeout_sec=timeout_sec,
                is_write=is_write,
                operation_id=operation_id,
                on_started=_on_started,
                on_completed=_on_completed,
                on_failed=_on_failed,
                on_cancelled=_on_cancelled,
            )
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._log(f"{method} ok ({elapsed_ms}ms)")
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except BridgeRPCError as err:
            if is_write:
                err.data.update(instance_id=self.instance_id, operation_id=operation_id)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._log(f"{method} error {err.error_type} ({elapsed_ms}ms)")
            return self._error_response(req_id, err)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._log(f"{method} internal error ({elapsed_ms}ms)")
            return self._error_response(
                req_id,
                BridgeRPCError(ErrorCode.INTERNAL_ERROR, "INTERNAL_ERROR", str(exc)),
            )

    @staticmethod
    def _error_response(req_id: Any, err: BridgeRPCError) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": err.to_rpc_error()}

    @staticmethod
    def _safe_send_error(
        conn: socket.socket,
        send_lock: threading.Lock,
        req_id: Any,
        err: BridgeRPCError,
    ) -> None:
        try:
            send_frame(
                conn,
                {"jsonrpc": "2.0", "id": req_id, "error": err.to_rpc_error()},
                send_lock=send_lock,
            )
        except OSError:
            pass

    def _log(self, msg: str) -> None:
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass
