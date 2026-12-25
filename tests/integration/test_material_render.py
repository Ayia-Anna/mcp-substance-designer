"""Native Designer PBR Render node, without opening an editor or touching a user graph."""

import os
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageStat
from scripts.recipe_previews import _package
from sd_mcp_bridge.handlers.material import (
    settings,
    sources,
    RENDER_URI,
    SKY_URI,
    sky_settings,
    lighting_setup,
    STUDIO_URI,
)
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


@pytest.mark.parametrize(
    "params,expected",
    [({}, 0.001), ({"displacement": 0}, 0), ({"displacement": 0.2}, 0.2)],
)
def test_preview_displacement(params, expected):
    assert settings(params)["displacement_intensity"] == expected


def test_source_mapping():
    nodes = [
        (
            "1",
            "sbs::compositing::output",
            {"identifier": "custom", "usages": [{"name": "baseColor"}]},
        ),
        ("2", "sbs::compositing::output", {"identifier": "ao"}),
    ]
    edges = [
        ("3", "pixels", "1", "inputNodeOutput"),
        ("4", "gray", "2", "inputNodeOutput"),
    ]
    assert sources(nodes, edges) == {
        "basecolor": ("3", "pixels"),
        "ambient_occlusion": ("4", "gray"),
    }
    with pytest.raises(BridgeRPCError):
        sources(nodes, edges + edges)
    with pytest.raises(BridgeRPCError):
        sources(nodes, [])
    assert (
        settings({"environment_rotation": -90})["envrionment_rotation_horizontal"]
        == 0.75
    )


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI not configured"
)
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
        dsl["connections"].append(
            {"from": "paint.unique_filter_output", "to": "render.basecolor"}
        )
        dsl["nodes"].append(
            {"ref": "sky", "type": SKY_URI, "params": sky_settings(options)}
        )
        dsl["connections"].append(
            {"from": "sky.output", "to": "render.environment_map"}
        )
        dsl["nodes"].append(
            {"ref": "render", "type": RENDER_URI, "params": settings(options)}
        )
        for channel in ("height", "normal", "roughness"):
            dsl["connections"].append(
                {"from": recipe["outputs"]["r2." + channel], "to": "render." + channel}
            )
        recipes.append(
            dict(
                id=name,
                batch_dsl=dsl,
                outputs={"color": "render.output"},
                color_outputs=["color"],
            )
        )
    _package(recipes, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8
    )
    for name in cases:
        with Image.open(tmp_path / "default" / f"atlas_{name}_color.png") as image:
            assert image.size == (256, 256)
            rgb = image.convert("RGB")
            assert max(ImageStat.Stat(rgb).stddev) > 1, name
            if name == "front":
                front = rgb
            else:
                assert (
                    max(ImageStat.Stat(ImageChops.difference(rgb, front)).mean) > 0.5
                ), name


def test_local_shape_enum_requires_readback():
    from types import SimpleNamespace
    from sd_mcp_bridge.handlers.material import set_shape

    current = SimpleNamespace(get=lambda: 0)
    plane = SimpleNamespace(get=lambda: 1)
    member = SimpleNamespace(getDefaultValue=lambda: plane)
    prop = SimpleNamespace(
        getType=lambda: SimpleNamespace(getEnumerators=lambda: [member])
    )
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


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_LIVE_MATERIAL_INSTANCE"),
    reason="Explicit live instance required",
)
@pytest.mark.asyncio
async def test_live_material_preserves_graph():
    import base64
    import json
    from io import BytesIO
    from sd_mcp_server.config import ServerConfig
    from sd_mcp_server.server import create_server

    iid = os.environ["SD_MCP_TEST_LIVE_MATERIAL_INSTANCE"]
    lighting = os.getenv("SD_MCP_TEST_LIVE_LIGHTING", "auto")
    mcp, client = create_server(ServerConfig())

    def snapshot():
        status = client.call("workspace.get_status", {}, instance_id=iid)
        graph = client.call(
            "workspace.get_graph_summary",
            {"graph_id": status["active_graph_id"], "internal_preflight": True},
            instance_id=iid,
        )
        return (
            graph["graph_id"],
            graph["revision"],
            graph["nodes"],
            graph["connections"],
            status["open_user_packages_count"],
        )

    try:
        before = snapshot()
        images = []
        for mesh in ("sphere", "plane", "cylinder"):
            result = await mcp.call_tool(
                "sd_render_material",
                {
                    "instance_id": iid,
                    "graph_id": before[0],
                    "mesh": mesh,
                    "size": 256,
                    "lighting": lighting,
                },
            )
            assert snapshot() == before
            assert not result.is_error, result.content[-1].text
            meta = json.loads(result.content[-1].text)
            assert (
                meta["evaluation_mode"] == "isolated_pbr_render"
                and meta["revision"] == before[1]
            )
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
        raise ServerError(
            ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", "offline"
        )

    monkeypatch.setattr(client, "call", inspect)
    try:
        for preset in ("grazing", "tiling", "closeup", "front"):
            result = await mcp.call_tool(
                "sd_render_material",
                {"graph_id": "test", "preset": preset, "camera_xy": [0.2, 0.7]},
            )
            assert result.is_error
        assert all(c["diffuse_samples"] == 128 and c["size"] == 2048 for c in calls)
        await mcp.call_tool(
            "sd_render_material", {"graph_id": "test", "quality": "final"}
        )
        assert calls[-1]["size"] == 2048
        await mcp.call_tool(
            "sd_render_material", {"graph_id": "test", "render_pass": "uv"}
        )
        assert calls[-1]["size"] == 512
        assert all(c["displacement"] == 0.001 for c in calls)
        await mcp.call_tool(
            "sd_render_material", {"graph_id": "test", "displacement": 0}
        )
        assert calls[-1]["displacement"] == 0
        assert calls[0]["camera_xy"] == [0.2, 0.7] and calls[0]["distance"] == 2.3
        assert calls[1]["tiling"] == 3 and calls[2]["distance"] == 1.3
        assert "distance" not in calls[3] and "tiling" not in calls[3]
    finally:
        client.close_all()


def test_lighting_selection():
    env = {"environment_map": (1, "output")}
    assert lighting_setup({}, env, {}) == ("graph", None, None)
    assert lighting_setup({"sun_xy": [0.4, 0.4]}, {}, {})[1] == SKY_URI
    for mode in ("graph", "unknown"):
        with pytest.raises(BridgeRPCError):
            lighting_setup({"lighting": mode}, {}, {})
    options = {}
    _, uri, panel = lighting_setup({"lighting": "studio"}, env, options)
    assert uri == STUDIO_URI and not env
    assert options["enable_post_effects"] is False
    assert panel["shape_color"] == [1, 1, 1]
    assert lighting_setup({"preset": "grazing"}, {}, {})[2]["offset"] != panel["offset"]
    assert lighting_setup({"lighting": "physical_sky"}, {}, {})[1] == SKY_URI


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI not configured"
)
def test_neutral_studio(tmp_path):
    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    recipes = []
    for name, material, options in [
        ("gray", [0.46] * 3, {}),
        ("tiles", [0.46] * 3, {"tiling": 3}),
        (
            "side",
            [0.46] * 3,
            {"preset": "grazing", "camera_xy": [0.58, 0.55], "distance": 2.3},
        ),
        ("red", [0.62, 0.29, 0.15], {}),
        ("metal", [0.76] * 3, {"mesh": "sphere", "distance": 2.5}),
        ("tube", [0.46] * 3, {"mesh": "cylinder", "distance": 2.5}),
    ]:
        values = settings(options)
        mode, uri, light = lighting_setup(options, {}, values)
        assert mode == "studio"
        nodes, connections = [], []
        for channel, rgb in (
            ("basecolor", material),
            ("roughness", [0.22 if name == "metal" else 0.6] * 3),
            ("metallic", [1 if name == "metal" else 0] * 3),
        ):
            nodes.append(
                dict(
                    ref=channel,
                    type="sbs::compositing::uniform",
                    params=dict(
                        colorswitch=channel == "basecolor", outputcolor=rgb + [1]
                    ),
                )
            )
            connections.append(
                {"from": channel + ".unique_filter_output", "to": "render." + channel}
            )
        nodes.extend(
            [
                dict(ref="studio", type=uri, params=light),
                dict(ref="render", type=RENDER_URI, params=values),
            ]
        )
        connections.append({"from": "studio.output", "to": "render.environment_map"})
        recipes.append(
            dict(
                id=name,
                batch_dsl=dict(nodes=nodes, connections=connections),
                outputs={"color": "render.output"},
                color_outputs=["color"],
            )
        )
    _package(recipes, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8
    )
    for recipe in recipes:
        name = recipe["id"]
        with Image.open(tmp_path / "default" / f"atlas_{name}_color.png") as im:
            rgb = im.convert("RGB")
            mean = ImageStat.Stat(rgb.crop((103, 103, 153, 153))).mean
            if name == "red":
                assert mean[0] > mean[1] > mean[2]
            else:
                assert max(mean) - min(mean) < 2
            if name in ("gray", "tiles"):
                assert abs(mean[0] - 117) < 8
            if name in ("tube", "metal"):
                assert ImageStat.Stat(rgb).stddev[0] > 15


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI not configured"
)
def test_lookdev_native(tmp_path):
    from sd_mcp_bridge.handlers.material import apply_controls, PASSES
    import numpy as np

    d = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    recipes = []

    def add(name, extra={}, **kwargs):
        opts = dict(
            mesh="sphere",
            distance=2.5,
            lighting="studio",
            displacement=0,
            preset="rim" if name.startswith("rim") else "front",
        )
        v = settings(opts)
        _, uri, light = lighting_setup(opts, {}, v)
        apply_controls(kwargs, dict(extra), v)
        nodes = []
        links = []
        for k, c in (
            dict(basecolor=[0.52, 0.42, 0.31], roughness=0.32, metallic=0.0) | extra
        ).items():
            rgb = c if isinstance(c, list) else [c] * 3
            nodes.append(
                dict(
                    ref=k,
                    type="sbs::compositing::uniform",
                    params=dict(colorswitch=isinstance(c, list), outputcolor=rgb + [1]),
                )
            )
            links.append({"from": k + ".unique_filter_output", "to": "render." + k})
        nodes += [
            dict(ref="studio", type=uri, params=light),
            dict(ref="render", type=RENDER_URI, params=v),
        ]
        links.append({"from": "studio.output", "to": "render.environment_map"})
        recipes.append(
            dict(
                id=name,
                batch_dsl=dict(nodes=nodes, connections=links),
                outputs={
                    p: "render." + p for p in (PASSES if name == "base" else ["output"])
                },
                color_outputs=list(PASSES),
            )
        )

    add("base")
    add("metal", dict(metallic=1.0))
    add("aniso", dict(metallic=1.0, anisotropyLevel=0.9, anisotropyAngle=0.25))
    add("ao", dict(ambient_occlusion=0.2), ambient_occlusion_intensity=1.0)
    add("spec", dict(specularlevel=0.95), dielectric_f0_input=1)
    add("coat", enable_clearcoat=True, clearcoat_weight=0.9)
    add(
        "sss",
        dict(translucency=0.8, scatteringdistancescale=[0.8, 0.35, 0.15]),
        enable_sss=True,
        scattering_distance=0.6,
    )
    _package(recipes, d / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=d)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8
    )

    def pixels(name, pin="output"):
        with Image.open(tmp_path / "default" / f"atlas_{name}_{pin}.png") as image:
            assert image.size == (256, 256)
            return np.asarray(image.convert("RGB"), float)

    for pin in PASSES:
        assert pixels("base", pin).std() > 0
    for name in ["aniso", "ao", "spec", "coat", "sss"]:
        assert (
            np.abs(pixels(name) - pixels("metal" if name == "aniso" else "base")).mean()
            > 0.01
        ), name


def test_diffuse_samples():
    assert settings({})["diffuse_quality"] == 7
    for level, count in enumerate((16, 32, 64, 128), 4):
        assert settings({"diffuse_samples": count})["diffuse_quality"] == level
    for count in (True, 8, 256, 512, 128.0):
        with pytest.raises(BridgeRPCError):
            settings({"diffuse_samples": count})
