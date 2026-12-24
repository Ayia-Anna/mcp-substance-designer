"""Read Designer viewports without changing focus, visibility or native widget handles."""
from __future__ import annotations

import re
from typing import Any

from .. import qt_compat
from ..sdk_errors import SDK_ERRORS


def _children(widget: Any) -> list[Any]:
    if not hasattr(widget, "findChildren"):
        return []
    cls = qt_compat.QtWidgets.QWidget if qt_compat.QtWidgets is not None else object
    return list(widget.findChildren(cls))


def _name(widget: Any) -> str:
    cls = widget.metaObject().className() if hasattr(widget, "metaObject") else type(widget).__name__
    return re.sub(r"[^a-z0-9]", "", (cls + " " + getattr(widget, "objectName", str)()).lower())


def _area(widget: Any) -> int:
    return getattr(widget, "width", int)() * getattr(widget, "height", int)()


def locate_widget(main: Any, target: str) -> Any:
    keys = {
        "3d_view": ("3dview", "view3d", "viewport3d"),
        "2d_view": ("2dview", "view2d", "viewport2d"),
        "graph_view": ("graphview", "nodegraph"),
    }[target]
    matches = []
    for child in _children(main):
        name = _name(child)
        title = getattr(child, "windowTitle", str)().lower()
        if any(k in name for k in keys) or title.endswith(target.replace("_", " ")):
            matches.append(child)
    # A generic GL widget may belong to a different panel. Never use it as a global match.
    return max(matches, key=lambda w: (getattr(w, "isVisible", lambda: True)(), _area(w)), default=None)


def _surfaces(root: Any) -> list[Any]:
    # Designer can wrap a native renderer in a dock containing several hidden layouts.
    surfaces = []
    for child in _children(root):
        if not child.isVisible() or _area(child) < max(1024, _area(root) // 6):
            continue
        if hasattr(child, "grabFramebuffer") or any(
            token in _name(child) for token in ("3dview", "view3d", "viewport", "render", "glwidget", "windowcontainer")
        ):
            surfaces.append(child)
    return sorted(surfaces, key=_area, reverse=True)[:6] + [root]


def _blank(frame: Any) -> bool:
    # Sample well inside the render area, away from dock borders, titles and status bars.
    img = frame.toImage() if hasattr(frame, "toImage") else frame
    w, h = img.width(), img.height()
    if w < 2 or h < 2:
        return True
    visible = 0
    for j in range(24):
        for i in range(32):
            c = img.pixelColor(int(w * (.1 + (i + .5) * .8 / 32)), int(h * (.2 + (j + .5) * .6 / 24)))
            if c.alpha() > 4 and max(c.red(), c.green(), c.blue()) > 4:
                visible += 1
                if visible >= 40:
                    return False
    return True


def _screen_region(widget: Any) -> Any:
    # Only an explicit opt-in reaches here. Do not call QWidget.winId() on an
    # alien child: that can create a native handle and disrupt the renderer.
    top = widget.window()
    if not top.isActiveWindow() or top.isMinimized():
        return None
    handle = top.windowHandle()
    if handle is None or not handle.isExposed():
        return None
    rect = widget.rect()
    rect.moveTopLeft(widget.mapTo(top, rect.topLeft()))
    if rect.isEmpty() or not top.rect().contains(rect):
        return None
    return handle.screen().grabWindow(int(handle.winId()), rect.x(), rect.y(), rect.width(), rect.height())


def capture(widget: Any, target: str, allow_screen_grab: bool, staging: Any) -> tuple[str, list[str]]:
    is_3d = target == "3d_view"
    surfaces = _surfaces(widget) if is_3d else [widget]
    attempts = []
    methods = [("grabFramebuffer", "opengl_grab_framebuffer"), ("grab", "widget_grab")]
    if allow_screen_grab:
        methods.append(("screen", "screen_grab_window"))
    for attr, method in methods:
        for surface in surfaces:
            if attr != "screen" and not hasattr(surface, attr):
                continue
            try:
                frame = _screen_region(surface) if attr == "screen" else getattr(surface, attr)()
                if frame is None or frame.isNull():
                    attempts.append(method + ":unavailable")
                elif is_3d and _blank(frame):
                    attempts.append(method + ":blank")
                elif frame.save(str(staging), "PNG"):
                    return method, attempts
                else:
                    attempts.append(method + ":save_failed")
            except SDK_ERRORS:
                attempts.append(method + ":failed")
    return "", attempts
