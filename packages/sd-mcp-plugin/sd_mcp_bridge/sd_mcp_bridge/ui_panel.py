from __future__ import annotations

import time
from typing import Any, Callable, Optional

from .handlers.python_exec import PermissionController
from .qt_compat import QtCore, QtWidgets


def _bind_python_toggle(checkbox, permissions, settings):
    # Only the request toggle is remembered. An approval is never persisted.
    key = "allowPythonPrompts"
    enabled = str(settings.value(key, True)).casefold() in ("true", "1")
    checkbox.setChecked(enabled)
    permissions.set_allow_execute_python(enabled)

    def changed(checked):
        permissions.set_allow_execute_python(checked)
        settings.setValue(key, checked)

    checkbox.toggled.connect(changed)


def create_bridge_dock_panel(
    *,
    ui_mgr: Any,
    instance_id: str,
    host: str,
    port: int,
    permissions: PermissionController,
    on_restart: Optional[Callable[[], None]] = None,
) -> Optional[dict[str, Any]]:
    """Build Substance Designer Dock Widget via `ui_mgr.newDockWidget(identifier, title)`.

    Provides:
    - Live status indicator (Listening / Connected / Stopped)
    - Host:Port & instance_id display
    - Remembered prompt preference for `sd_execute_python` and per-call QMessageBox approval
    - Read-only request audit log viewer
    """
    if QtWidgets is None or ui_mgr is None or not hasattr(ui_mgr, "newDockWidget"):
        return None

    container = ui_mgr.newDockWidget("sd_mcp_bridge_dock", "MCP Bridge")
    if container is None:
        return None

    layout = QtWidgets.QVBoxLayout(container)
    layout.setContentsMargins(8, 8, 8, 8)

    status_label = QtWidgets.QLabel(f"Status: Listening on {host}:{port}")
    inst_label = QtWidgets.QLabel(f"Instance: {instance_id}")
    layout.addWidget(status_label)
    layout.addWidget(inst_label)

    py_checkbox = QtWidgets.QCheckBox("Allow Python requests (saved locally, approve each execution)")
    layout.addWidget(py_checkbox)

    # Per-call approval callback running on Designer's Qt main thread
    def _prompt_approval(code_preview: str, digest: str) -> bool:
        box = QtWidgets.QMessageBox(container)
        box.setWindowTitle("MCP Bridge: Approve Python Execution")
        box.setText(f"An MCP agent requested Python execution (sha256: {digest}). Allow once?")
        box.setDetailedText(code_preview)
        buttons = getattr(QtWidgets.QMessageBox, "StandardButton", QtWidgets.QMessageBox)
        box.setStandardButtons(buttons.Yes | buttons.No)
        box.setDefaultButton(buttons.No)
        res = box.exec() if hasattr(box, "exec") else box.exec_()
        return res == buttons.Yes

    permissions.set_approval_callback(_prompt_approval)
    _bind_python_toggle(py_checkbox, permissions, QtCore.QSettings("sd_mcp_bridge", "Designer"))

    if on_restart is not None:
        restart_btn = QtWidgets.QPushButton("Restart Bridge")
        restart_btn.clicked.connect(on_restart)
        layout.addWidget(restart_btn)

    log_view = QtWidgets.QPlainTextEdit()
    log_view.setReadOnly(True)
    log_view.setMaximumBlockCount(200)
    layout.addWidget(log_view)

    def append_log(message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        # Marshal log append safely if called from background RPC thread
        if QtCore is not None and hasattr(QtCore, "QMetaObject"):
            try:
                QtCore.QMetaObject.invokeMethod(
                    log_view,
                    "appendPlainText",
                    QtCore.Qt.ConnectionType.QueuedConnection
                    if hasattr(QtCore.Qt, "ConnectionType")
                    else QtCore.Qt.QueuedConnection,
                    QtCore.Q_ARG(str, line),
                )
                return
            except Exception:
                pass
        if QtCore is None or QtCore.QThread.currentThread() != log_view.thread():
            return
        try:
            log_view.appendPlainText(line)
        except Exception:
            pass

    return {
        "widget": container,
        "status_label": status_label,
        "py_checkbox": py_checkbox,
        "log_view": log_view,
        "append_log": append_log,
    }
