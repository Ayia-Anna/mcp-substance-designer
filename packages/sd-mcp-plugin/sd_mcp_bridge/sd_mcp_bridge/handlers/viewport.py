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
            token in _name(child)
            for token in ("3dview", "view3d", "viewport", "render", "glwidget", "windowcontainer")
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
            c = img.pixelColor(int(w * (0.1 + (i + 0.5) * 0.8 / 32)), int(h * (0.2 + (j + 0.5) * 0.6 / 24)))
            if c.alpha() > 4 and max(c.red(), c.green(), c.blue()) > 4:
                visible += 1
                if visible >= 40:
                    return False
    return True


def describe_view(main: Any, diagnostics: bool) -> dict[str, Any]:
    """Inspect metadata only. Never trigger actions or read arbitrary property values."""
    root = locate_widget(main, "3d_view") if main is not None else None
    visible = bool(
        root is not None
        and root.isVisible()
        and getattr(main, "isVisible", lambda: True)()
        and not getattr(main, "isMinimized", lambda: False)()
    )
    surfaces = _surfaces(root) if visible else []
    state = {
        "found": root is not None,
        "visible": visible,
        "framebuffer_api": any(callable(getattr(w, "grabFramebuffer", None)) for w in surfaces),
        "scene_controls": [],
        "qt_binding": qt_compat.QT_BINDING_NAME,
    }
    if root is None:
        return state
    state["panel_size"] = [root.width(), root.height()] if hasattr(root, "width") else None
    # Only report recognized labels, never arbitrary filenames or document titles.
    title = getattr(root, "windowTitle", str)().lower()
    for field, labels in (
        ("mesh_hint", ("rounded cube", "rounded cylinder", "plane", "sphere", "torus")),
        ("renderer_hint", ("rasterizer", "iray", "gpu path tracer", "opengl")),
    ):
        state[field] = next((label for label in labels if re.search(r"\b" + label + r"\b", title)), None)
    if diagnostics:
        terms = re.compile(
            "camera|orbit|zoom|mesh|scene|light|environment|exposure|render|framebuffer|hdri|"
            "viewport|iray|raster|geometry|tessell|shading|sbsscn|view3d|3dview",
            re.I,
        )
        members = set()
        classes = set()
        seen = set()
        actions = []
        # Do not open menus. Read only pre-existing actions with known static labels.
        labels = {
            "plane",
            "sphere",
            "rounded cube",
            "rounded cylinder",
            "torus",
            "rasterizer",
            "gpu path tracer",
            "iray",
            "opengl",
            "reset camera",
            "reset scene",
            "save state file",
            "load state file",
            "load state file with mesh",
            "save render",
        }
        objects = (
            root.findChildren(qt_compat.QtCore.QObject)
            if qt_compat.QtCore and hasattr(root, "findChildren")
            else _children(root)
        )
        for widget in [root] + objects[:2048]:
            if not hasattr(widget, "metaObject"):
                continue
            if qt_compat.QAction and isinstance(widget, qt_compat.QAction):
                label = widget.text().replace("&", "").lower().strip().rstrip(".\u2026")
                if label in labels:
                    actions.append(
                        {"label": label, "enabled": widget.isEnabled(), "checked": widget.isChecked()}
                    )
            meta = widget.metaObject()
            while meta and meta.className() not in seen:
                cls = meta.className()
                seen.add(cls)
                if widget is root or terms.search(cls) or not cls.startswith("Q"):
                    classes.add(cls)
                for i in range(meta.propertyOffset(), meta.propertyCount()):
                    prop = meta.property(i)
                    if terms.search(prop.name()):
                        members.add((cls, prop.name(), "property", prop.isWritable()))
                for i in range(meta.methodOffset(), meta.methodCount()):
                    signature = bytes(meta.method(i).methodSignature()).decode("ascii", "ignore")
                    if terms.search(signature):
                        members.add((cls, signature, "method", False))
                meta = meta.superClass()
        state["known_actions"] = actions[:32]
        state["qt_classes"] = sorted(classes)[:64]
        state["qt_members"] = [
            {"class": c, "name": n, "kind": k, "writable_property": w} for c, n, k, w in sorted(members)[:128]
        ]
        state["surfaces"] = [
            {
                "class": w.metaObject().className(),
                "size": [w.width(), w.height()],
                "framebuffer": callable(getattr(w, "grabFramebuffer", None)),
            }
            for w in surfaces
            if hasattr(w, "metaObject")
        ]
        try:
            from sd.api.sdresourcescene import SDResourceScene

            state["resource_primitives"] = [
                p.getId() for p in SDResourceScene.sGetAvailablePrimitiveDefinitions()
            ][:64]
        except SDK_ERRORS:
            state["resource_primitives"] = None
    return state


def capture(widget: Any, target: str, framebuffer_only: bool, staging: Any) -> tuple[str, list[str]]:
    is_3d = target == "3d_view"
    surfaces = _surfaces(widget) if is_3d else [widget]
    attempts = []
    methods = [("grabFramebuffer", "opengl_grab_framebuffer")]
    if not framebuffer_only:
        methods.append(("grab", "widget_grab"))
    for attr, method in methods:
        for surface in surfaces:
            if not callable(getattr(surface, attr, None)):
                continue
            try:
                frame = getattr(surface, attr)()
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
