"""Native Designer PBR Render node, without opening an editor or touching a user graph."""

import os
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageStat
from scripts.recipe_previews import _package
from sd_mcp_bridge.handlers.material import settings, sources, RENDER_URI, SKY_URI, sky_settings
from sd_mcp_bridge.protocol import BridgeRPCError
from sd_mcp_server.recipes.compose import compose_recipes
from sd_mcp_server.sat import SATBackend


@pytest.mark.parametrize(
    "args",
    [
        {"mesh": "fbx"},
        {"camera_xy": [0]},
        {"fov": 0},
        {"exposure": float("nan")},
        {"tiling": True},
        {"displacement": 0.51},
        {"distance": -1},
    ],
)
def test_invalid_render(args):
    with pytest.raises(BridgeRPCError):
        settings(args)


def test_source_mapping():
    nodes = [
        ("1", "sbs::compositing::output", {"identifier": "custom", "usages": [{"name": "baseColor"}]}),
        ("2", "sbs::compositing::output", {"identifier": "ao"}),
    ]
    edges = [("3", "pixels", "1", "inputNodeOutput"), ("4", "gray", "2", "inputNodeOutput")]
    assert sources(nodes, edges) == {"basecolor": ("3", "pixels"), "ambient_occlusion": ("4", "gray")}
    with pytest.raises(BridgeRPCError):
        sources(nodes, edges + edges)
    with pytest.raises(BridgeRPCError):
        sources(nodes, [])
    assert settings({"environment_rotation": -90})["envrionment_rotation_horizontal"] == 0.75


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI not configured")
def test_native_material(tmp_path):
    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    cases = {
        "front": {},
        "ball": {"mesh": "sphere"},
        "tube": {"mesh": "cylinder"},
        "side": {"camera_xy": [0.58, 0.55]},
        "light": {"environment_rotation": 120},
        "sun": {"sun_xy": [0.3, 0.4]},
        "dim": {"sky_intensity": 0.25, "sun_intensity": 0},
        "tiles": {"tiling": 3},
        "exposure": {"exposure": -1},
        "closeup": {"distance": 1.3},
    }
    recipes = []
    for name, options in cases.items():
        recipe = compose_recipes(["brick_wall_height", "pbr_height_to_maps"])
        dsl = recipe["batch_dsl"]
        dsl["nodes"].append(
            {
                "ref": "paint",
                "type": "sbs::compositing::uniform",
                "params": {"colorswitch": True, "outputcolor": [0.65, 0.38, 0.21, 1.0]},
            }
        )
        dsl["connections"].append({"from": "paint.unique_filter_output", "to": "render.basecolor"})
        dsl["nodes"].append({"ref": "sky", "type": SKY_URI, "params": sky_settings(options)})
        dsl["connections"].append({"from": "sky.output", "to": "render.environment_map"})
        dsl["nodes"].append({"ref": "render", "type": RENDER_URI, "params": settings(options)})
        for channel in ("height", "normal", "roughness"):
            dsl["connections"].append({"from": recipe["outputs"]["r2." + channel], "to": "render." + channel})
        recipes.append(
            dict(id=name, batch_dsl=dsl, outputs={"color": "render.output"}, color_outputs=["color"])
        )
    _package(recipes, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)
    for name in cases:
        with Image.open(tmp_path / "default" / f"atlas_{name}_color.png") as image:
            assert image.size == (256, 256)
            rgb = image.convert("RGB")
            assert max(ImageStat.Stat(rgb).stddev) > 1, name
            if name == "front":
                front = rgb
            else:
                assert max(ImageStat.Stat(ImageChops.difference(rgb, front)).mean) > 0.5, name


def test_local_shape_enum_requires_readback():
    from types import SimpleNamespace
    from sd_mcp_bridge.handlers.material import set_shape

    current = SimpleNamespace(get=lambda: 0)
    plane = SimpleNamespace(get=lambda: 1)
    member = SimpleNamespace(getDefaultValue=lambda: plane)
    prop = SimpleNamespace(getType=lambda: SimpleNamespace(getEnumerators=lambda: [member]))
    node = SimpleNamespace(getPropertyValue=lambda _: current)
    set_shape(node, prop, 0, None)
    node.setInputPropertyValueFromId = lambda *_: None
    with pytest.raises(ValueError, match="verify PBR shape"):
        set_shape(node, prop, 1, None)

    def assign(name, candidate):
        nonlocal current
        assert name == "shape" and candidate is plane
        current = candidate

    node.setInputPropertyValueFromId = assign
    set_shape(node, prop, 1, None)
    assert current is plane


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_LIVE_MATERIAL_INSTANCE"), reason="Explicit live instance required")
@pytest.mark.asyncio
async def test_live_material_preserves_graph():
    import base64
    import json
    from io import BytesIO
    from sd_mcp_server.config import ServerConfig
    from sd_mcp_server.server import create_server

    iid = os.environ["SD_MCP_TEST_LIVE_MATERIAL_INSTANCE"]
    mcp, client = create_server(ServerConfig())

    def snapshot():
        status = client.call("workspace.get_status", {}, instance_id=iid)
        graph = client.call("workspace.get_graph_summary", {
            "graph_id": status["active_graph_id"], "internal_preflight": True
        }, instance_id=iid)
        return graph["graph_id"], graph["revision"], graph["nodes"], graph["connections"], status["open_user_packages_count"]

    try:
        before = snapshot()
        images = []
        for mesh in ("sphere", "plane", "cylinder"):
            result = await mcp.call_tool("sd_render_material", {
                "instance_id": iid, "graph_id": before[0], "mesh": mesh, "size": 256
            })
            assert snapshot() == before
            assert not result.is_error, result.content[-1].text
            meta = json.loads(result.content[-1].text)
            assert meta["evaluation_mode"] == "isolated_pbr_render" and meta["revision"] == before[1]
            with Image.open(BytesIO(base64.b64decode(result.content[0].data))) as image:
                assert image.size == (256, 256)
                images.append(image.convert("RGB").tobytes())
        assert len(set(images)) == 3
    finally:
        client.close_all()


@pytest.mark.asyncio
async def test_material_preset_override(tmp_path, monkeypatch):
    from sd_mcp_server.config import ServerConfig
    from sd_mcp_server.server import create_server
    from sd_mcp_server.protocol import BridgeRPCError as ServerError, ErrorCode

    mcp, client = create_server(ServerConfig(state_dir=tmp_path))
    calls = []

    def inspect(method, params, **kwargs):
        assert method == "preview.render_material"
        calls.append(params)
        raise ServerError(ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", "offline")

    monkeypatch.setattr(client, "call", inspect)
    try:
        for preset in ("grazing", "tiling", "closeup", "front"):
            result = await mcp.call_tool("sd_render_material", {
                "graph_id": "test", "preset": preset, "camera_xy": [0.2, 0.7]
            })
            assert result.is_error
        assert calls[0]["camera_xy"] == [0.2, 0.7] and calls[0]["distance"] == 2.3
        assert calls[1]["tiling"] == 3 and calls[2]["distance"] == 1.3
        assert "distance" not in calls[3] and "tiling" not in calls[3]
    finally:
        client.close_all()
