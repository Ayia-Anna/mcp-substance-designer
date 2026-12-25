from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from sd_mcp_bridge.handlers import viewport
from sd_mcp_server.protocol import BridgeRPCError
from sd_mcp_server.vision.preview import load_captured_viewport_image

from tests.fakes import FakePixmap, FakeViewportWidget


@pytest.mark.parametrize("color", [(0, 0, 0, 255), (255, 255, 255, 0)])
def test_legacy_bridge_blank_with_dividers(tmp_path: Path, color):
    relative = "cap_1234567890abcdef/capture.png"
    path = tmp_path / "tmp" / "test" / relative
    path.parent.mkdir(parents=True)
    im = Image.new("RGBA", (1454, 518), color)
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, 1453, 517), outline="gray", width=14)
    draw.line((727, 0, 727, 517), fill="gray", width=8)
    draw.line((0, 259, 1453, 259), fill="gray", width=8)
    im.save(path)
    with pytest.raises(BridgeRPCError, match="blank"):
        load_captured_viewport_image(
            state_dir=tmp_path, instance_id="test", relative_path=relative, reject_blank_3d=True
        )
    assert not path.parent.exists()


def test_renderer_in_visible_dock_precedes_blank_wrapper(tmp_path):
    root = FakeViewportWidget("DesignerDock")
    root.windowTitle = lambda: "Rounded cube - Rasterizer - 3D VIEW"
    child = FakeViewportWidget("GLWidget")
    child.width = lambda: 500
    child.height = lambda: 400
    child.grabFramebuffer = lambda: FakePixmap(color=(0, 0, 0, 255))
    child.grab = lambda: FakePixmap(color=(11, 9, 7, 255))
    root.findChildren = lambda cls: [child]
    main = FakeViewportWidget("main")
    main.findChildren = lambda cls: [FakeViewportWidget("OtherGLWidget"), root]
    assert viewport.locate_widget(main, "3d_view") is root
    path = tmp_path / "frame.png"
    assert viewport.capture(root, "3d_view", False, path) == (
        "widget_grab", ["opengl_grab_framebuffer:blank"]
    )
    with Image.open(path) as image:
        assert image.getpixel((0, 0)) == (11, 9, 7, 255)


def test_strict_framebuffer_never_reads_screen_or_widget(tmp_path):
    widget = FakeViewportWidget("view3d")
    widget.grab = lambda: pytest.fail("no widget fallback")
    widget.window = lambda: pytest.fail("no desktop access")
    path = tmp_path / "frame.png"
    assert viewport.capture(widget, "3d_view", True, path) == ("", [])
    widget.grabFramebuffer = lambda: FakePixmap(color=(0, 0, 0, 255))
    assert viewport.capture(widget, "3d_view", True, path) == ("", ["opengl_grab_framebuffer:blank"])
    assert not path.exists()


def test_view_metadata_does_not_disclose_titles():
    root = FakeViewportWidget("view3d")
    root.windowTitle = lambda: "private project - Rounded Cube - Rasterizer - 3D VIEW"
    main = FakeViewportWidget("main")
    main.findChildren = lambda cls: [root]
    state = viewport.describe_view(main, True)
    assert state["mesh_hint"] == "rounded cube" and state["renderer_hint"] == "rasterizer"
    assert "private" not in str(state)
    main.isMinimized = lambda: True
    assert not viewport.describe_view(main, False)["visible"]


def test_view_diagnostics_only_read_known_actions(monkeypatch):
    from types import SimpleNamespace

    class Action:
        def __init__(self, label):
            self.label = label

        def text(self):
            return self.label

        def isEnabled(self):
            return True

        def isChecked(self):
            return False

        def trigger(self):
            pytest.fail("diagnostics must never trigger actions")

        def metaObject(self):
            return None

    monkeypatch.setattr(viewport.qt_compat, "QAction", Action)
    monkeypatch.setattr(viewport.qt_compat, "QtCore", SimpleNamespace(QObject=Action))
    root = FakeViewportWidget("view3d")
    root.findChildren = lambda cls: [Action("private file"), Action("&Sphere")] if cls is Action else []
    main = FakeViewportWidget("main")
    main.findChildren = lambda cls: [root]
    assert "known_actions" not in viewport.describe_view(main, False)
    assert viewport.describe_view(main, True)["known_actions"] == [
        {"label": "sphere", "enabled": True, "checked": False}
    ]
