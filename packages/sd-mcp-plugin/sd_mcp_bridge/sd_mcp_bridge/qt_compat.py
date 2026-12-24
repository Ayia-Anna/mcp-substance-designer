from __future__ import annotations

import sys
from typing import Any

QtCore: Any = None
QtGui: Any = None
QtWidgets: Any = None
QAction: Any = None
PYSIDE_VERSION: int = 0
QT_BINDING_NAME: str = "none"
QUEUED_CONNECTION: Any = None


def _detect_qt() -> None:
    global QtCore, QtGui, QtWidgets, QAction, PYSIDE_VERSION, QT_BINDING_NAME, QUEUED_CONNECTION

    # Prefer whichever Qt binding is already loaded by the host (avoid injecting a second Qt).
    if "PySide6" in sys.modules:
        from PySide6 import QtCore as _QtCore, QtGui as _QtGui, QtWidgets as _QtWidgets
        QtCore, QtGui, QtWidgets = _QtCore, _QtGui, _QtWidgets
        QAction = _QtGui.QAction
        PYSIDE_VERSION = 6
        QT_BINDING_NAME = "PySide6"
        QUEUED_CONNECTION = QtCore.Qt.ConnectionType.QueuedConnection
        return

    if "PySide2" in sys.modules:
        from PySide2 import QtCore as _QtCore, QtGui as _QtGui, QtWidgets as _QtWidgets
        QtCore, QtGui, QtWidgets = _QtCore, _QtGui, _QtWidgets
        QAction = _QtWidgets.QAction
        PYSIDE_VERSION = 2
        QT_BINDING_NAME = "PySide2"
        QUEUED_CONNECTION = QtCore.Qt.QueuedConnection
        return

    try:
        from PySide6 import QtCore as _QtCore, QtGui as _QtGui, QtWidgets as _QtWidgets
        QtCore, QtGui, QtWidgets = _QtCore, _QtGui, _QtWidgets
        QAction = _QtGui.QAction
        PYSIDE_VERSION = 6
        QT_BINDING_NAME = "PySide6"
        QUEUED_CONNECTION = QtCore.Qt.ConnectionType.QueuedConnection
        return
    except ImportError:
        pass

    try:
        from PySide2 import QtCore as _QtCore, QtGui as _QtGui, QtWidgets as _QtWidgets
        QtCore, QtGui, QtWidgets = _QtCore, _QtGui, _QtWidgets
        QAction = _QtWidgets.QAction
        PYSIDE_VERSION = 2
        QT_BINDING_NAME = "PySide2"
        QUEUED_CONNECTION = QtCore.Qt.QueuedConnection
    except ImportError:
        pass


_detect_qt()


def has_qt_app() -> bool:
    if QtWidgets is None:
        return False
    try:
        return QtWidgets.QApplication.instance() is not None
    except Exception:
        return False


def has_active_modal_widget() -> bool:
    if QtWidgets is None:
        return False
    try:
        app = QtWidgets.QApplication.instance()
        if app is None:
            return False
        return app.activeModalWidget() is not None
    except Exception:
        return False
