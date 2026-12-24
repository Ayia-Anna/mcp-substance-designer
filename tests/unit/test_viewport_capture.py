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


def test_screen_requires_opt_in_and_active_window(monkeypatch, tmp_path):
    widget = FakeViewportWidget("view3d")
    widget.grab = lambda: FakePixmap(color=(0, 0, 0, 255))
    path = tmp_path / "frame.png"
    widget.window = lambda: widget
    widget.isActiveWindow = lambda: False
    widget.windowHandle = lambda: pytest.fail("must not capture background window")
    assert viewport.capture(widget, "3d_view", True, path)[0] == ""
    monkeypatch.setattr(viewport, "_screen_region", lambda w: pytest.fail("must not read screen"))
    assert viewport.capture(widget, "3d_view", False, path) == ("", ["widget_grab:blank"])
    assert not path.exists()
    assert viewport.capture(widget, "2d_view", False, path)[0] == "widget_grab"
    monkeypatch.setattr(viewport, "_screen_region", lambda w: FakePixmap())
    assert viewport.capture(widget, "3d_view", True, path)[0] == "screen_grab_window"
