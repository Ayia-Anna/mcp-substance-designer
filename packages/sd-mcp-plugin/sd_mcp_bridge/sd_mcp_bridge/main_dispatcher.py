from __future__ import annotations

import queue
import threading
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from time import monotonic
from typing import Any, Callable, Optional

from .protocol import BridgeRPCError, ErrorCode
from .qt_compat import QUEUED_CONNECTION, QtCore, has_active_modal_widget, has_qt_app
from .sdk_errors import APIException

HandlerFn = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass
class _DispatchTicket:
    method: str
    params: dict[str, Any]
    future: Future
    deadline: float
    is_write: bool
    on_started: Optional[Callable[[], None]] = None
    on_completed: Optional[Callable[[dict[str, Any]], None]] = None
    on_failed: Optional[Callable[[Exception], None]] = None
    on_cancelled: Optional[Callable[[str], None]] = None


class _CoreExecutionEngine:
    """Shared execution guard used by both Qt-backed and headless dispatchers."""

    def __init__(
        self,
        handler_registry: dict[str, HandlerFn],
        max_pending: int = 32,
        modal_check: Callable[[], bool] = has_active_modal_widget,
    ) -> None:
        self._registry = handler_registry
        self._max_pending = max_pending
        self._modal_check = modal_check
        self._state_lock = threading.Lock()
        self._pending: set[Future] = set()
        self._shutting_down = False
        self._active_count = 0
        self._idle_cond = threading.Condition(self._state_lock)
        self._main_thread_ident: Optional[int] = None

    def set_main_thread_ident(self, ident: int) -> None:
        self._main_thread_ident = ident

    def reserve_slot(self, future: Future) -> None:
        with self._state_lock:
            if self._shutting_down:
                raise BridgeRPCError(
                    ErrorCode.BUSY,
                    "BUSY",
                    "Plugin bridge is shutting down; rejecting new request.",
                )
            if len(self._pending) >= self._max_pending:
                raise BridgeRPCError(
                    ErrorCode.BUSY,
                    "BUSY",
                    f"Main-thread dispatch queue is full ({self._max_pending} pending requests).",
                )
            self._pending.add(future)

    def release_slot(self, future: Future) -> None:
        with self._state_lock:
            self._pending.discard(future)

    def is_on_main_thread(self) -> bool:
        return self._main_thread_ident is not None and threading.get_ident() == self._main_thread_ident

    def execute_ticket(self, ticket: _DispatchTicket) -> None:
        self.release_slot(ticket.future)
        if not ticket.future.set_running_or_notify_cancel():
            return

        if self._shutting_down:
            err = BridgeRPCError(
                ErrorCode.BUSY,
                "BUSY",
                "Plugin bridge is shutting down.",
                data={"recovery": "not_started"},
            )
            self._finish_failed(ticket, err)
            return

        if monotonic() >= ticket.deadline:
            err = BridgeRPCError(
                ErrorCode.MAIN_THREAD_TIMEOUT,
                "MAIN_THREAD_TIMEOUT",
                f"Request '{ticket.method}' expired in queue before starting.",
                data={"recovery": "not_started"},
            )
            if ticket.on_cancelled:
                ticket.on_cancelled(err.message)
            ticket.future.set_exception(err)
            return

        if ticket.is_write and self._modal_check():
            err = BridgeRPCError(
                ErrorCode.BUSY,
                "BUSY",
                "Substance Designer has an open modal dialog; rejecting write operation.",
                data={"recovery": "not_started"},
            )
            self._finish_failed(ticket, err)
            return

        with self._state_lock:
            if self._active_count:
                err = BridgeRPCError(
                    ErrorCode.BUSY,
                    "BUSY",
                    "Another Designer operation is already executing on the main thread (nested event loop re-entrancy blocked).",
                    data={"recovery": "not_started"},
                )
                self._finish_failed(ticket, err)
                return
            self._active_count += 1

        try:
            if ticket.on_started:
                ticket.on_started()
            handler = self._registry.get(ticket.method)
            if handler is None:
                raise BridgeRPCError(
                    ErrorCode.METHOD_NOT_FOUND,
                    "METHOD_NOT_FOUND",
                    f"Unknown RPC method: {ticket.method}",
                )
            result = handler(ticket.params)
            if ticket.on_completed:
                ticket.on_completed(result)
            ticket.future.set_result(result)
        except APIException as exc:
            self._finish_failed(ticket, RuntimeError(f"Designer API error: {exc}"))
        except Exception as exc:
            self._finish_failed(ticket, exc)
        finally:
            with self._state_lock:
                self._active_count = max(0, self._active_count - 1)
                if self._active_count == 0:
                    self._idle_cond.notify_all()

    @staticmethod
    def _finish_failed(ticket: _DispatchTicket, exc: Exception) -> None:
        if ticket.on_failed:
            ticket.on_failed(exc)
        ticket.future.set_exception(exc)

    def begin_shutdown(self, wait_timeout: float = 5.0) -> None:
        with self._state_lock:
            self._shutting_down = True
            for future in self._pending:
                future.cancel()
            self._pending.clear()
            if self.is_on_main_thread():
                # Never block the main thread waiting for itself.
                return
            end = monotonic() + wait_timeout
            while self._active_count > 0:
                remaining = end - monotonic()
                if remaining <= 0:
                    break
                self._idle_cond.wait(timeout=remaining)


if QtCore is not None:

    class _QtMainBridge(QtCore.QObject):
        _dispatch_signal = QtCore.Signal(object)

        def __init__(self, engine: _CoreExecutionEngine, parent: Any = None) -> None:
            super().__init__(parent)
            self._engine = engine
            self._dispatch_signal.connect(self._on_ticket, QUEUED_CONNECTION)

        def post(self, ticket: _DispatchTicket) -> None:
            self._dispatch_signal.emit(ticket)

        @QtCore.Slot(object)
        def _on_ticket(self, ticket: _DispatchTicket) -> None:
            self._engine.execute_ticket(ticket)

        def shutdown(self) -> None:
            try:
                self._dispatch_signal.disconnect(self._on_ticket)
            except Exception:
                pass


class MainThreadDispatcher:
    """Thread-safe dispatcher marshalling RPC handlers onto Designer's main thread.

    Uses Qt `Signal/Slot` with `Qt.QueuedConnection` when running inside Qt, or a
    dedicated single worker thread when running in headless unit tests.
    """

    def __init__(
        self,
        handler_registry: dict[str, HandlerFn],
        *,
        use_qt: Optional[bool] = None,
        max_pending: int = 32,
        modal_check: Callable[[], bool] = has_active_modal_widget,
    ) -> None:
        self._engine = _CoreExecutionEngine(
            handler_registry=handler_registry,
            max_pending=max_pending,
            modal_check=modal_check,
        )
        self._use_qt = has_qt_app() if use_qt is None else use_qt
        self._qt_bridge: Any = None
        self._queue: Optional[queue.Queue[Optional[_DispatchTicket]]] = None
        self._thread: Optional[threading.Thread] = None

        if self._use_qt:
            if QtCore is None:
                raise RuntimeError("Qt requested for MainThreadDispatcher, but PySide is unavailable")
            self._engine.set_main_thread_ident(threading.get_ident())
            self._qt_bridge = _QtMainBridge(self._engine)
        else:
            self._queue = queue.Queue()
            self._thread = threading.Thread(
                target=self._headless_loop,
                name="sd-mcp-headless-main",
                daemon=True,
            )
            self._thread.start()

    def _headless_loop(self) -> None:
        self._engine.set_main_thread_ident(threading.get_ident())
        assert self._queue is not None
        while True:
            ticket = self._queue.get()
            if ticket is None:
                break
            self._engine.execute_ticket(ticket)

    def invoke_sync(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_sec: float = 30.0,
        is_write: bool = False,
        operation_id: Optional[str] = None,
        on_started: Optional[Callable[[], None]] = None,
        on_completed: Optional[Callable[[dict[str, Any]], None]] = None,
        on_failed: Optional[Callable[[Exception], None]] = None,
        on_cancelled: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        if self._engine.is_on_main_thread():
            raise BridgeRPCError(
                ErrorCode.BUSY,
                "BUSY",
                "Main thread cannot synchronously invoke itself.",
            )

        future: Future = Future()
        deadline = monotonic() + timeout_sec
        ticket = _DispatchTicket(
            method=method,
            params=params,
            future=future,
            deadline=deadline,
            is_write=is_write,
            on_started=on_started,
            on_completed=on_completed,
            on_failed=on_failed,
            on_cancelled=on_cancelled,
        )

        try:
            self._engine.reserve_slot(future)
            if self._use_qt:
                self._qt_bridge.post(ticket)
            else:
                assert self._queue is not None
                self._queue.put(ticket)
        except Exception as exc:
            self._engine.release_slot(future)
            if on_failed:
                on_failed(exc)
            raise

        try:
            return future.result(timeout=timeout_sec)
        except CancelledError:
            if not future.cancelled():
                raise
            if on_cancelled:
                on_cancelled("Bridge shutdown before dispatch")
            raise BridgeRPCError(
                ErrorCode.BUSY, "BUSY", "Bridge stopped before dispatch.", data={"recovery": "not_started"}
            ) from None
        except FutureTimeout:
            if future.done():
                return future.result()
            if future.cancel():
                msg = f"Request '{method}' timed out after {timeout_sec:.1f}s and was cancelled before starting."
                if on_cancelled:
                    on_cancelled(msg)
                raise BridgeRPCError(
                    ErrorCode.MAIN_THREAD_TIMEOUT,
                    "MAIN_THREAD_TIMEOUT",
                    msg,
                    data={
                        "operation_id": operation_id,
                        "recovery": "not_started",
                        "suggestion": "Check whether Substance Designer has an open modal dialog or busy queue.",
                    },
                ) from None
            if future.done():
                return future.result()
            raise BridgeRPCError(
                ErrorCode.OUTCOME_UNKNOWN,
                "OUTCOME_UNKNOWN",
                f"Request '{method}' timed out after {timeout_sec:.1f}s while already running on the main thread.",
                data={
                    "operation_id": operation_id,
                    "recovery": "unknown",
                    "suggestion": "Call sd_get_operation_status with this operation_id before retrying; do not blindly retry.",
                },
            ) from None

    def shutdown(self, wait_timeout: float = 5.0) -> None:
        self._engine.begin_shutdown(wait_timeout=wait_timeout)
        if self._use_qt and self._qt_bridge is not None:
            self._qt_bridge.shutdown()
        elif self._queue is not None and self._thread is not None:
            self._queue.put(None)
            if not self._engine.is_on_main_thread():
                self._thread.join(timeout=wait_timeout)
