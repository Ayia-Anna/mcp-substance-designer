"""Compare the native PBR node passes with and without shared material inputs."""

import os
from pathlib import Path

import pytest
from PIL import Image, ImageChops
from sd_mcp_bridge.handlers.material import RENDER_URI, lighting_setup, settings
from sd_mcp_server.sat import SATBackend

from scripts.recipe_previews import _package


def _scene(name, cameras):
    nodes = [
        {
            "ref": channel,
            "type": "sbs::compositing::uniform",
            "params": {"colorswitch": channel == "basecolor", "outputcolor": rgb + [1]},
        }
        for channel, rgb in (
            ("basecolor", [0.31, 0.46, 0.52]),
            ("roughness", [0.55] * 3),
        )
    ]
    outputs, connections = {}, []
    for preset, options in cameras.items():
        options = {
            "preset": preset,
            "lighting": "studio",
            "diffuse_samples": 128,
            **options,
        }
        values = settings(options)
        _, uri, light = lighting_setup(options, {}, values)
        studio = "light_" + preset
        nodes.extend(
            [
                {"ref": studio, "type": uri, "params": light},
                {"ref": preset, "type": RENDER_URI, "params": values},
            ]
        )
        connections.append(
            {"from": studio + ".output", "to": preset + ".environment_map"}
        )
        for channel in ("basecolor", "roughness"):
            connections.append(
                {
                    "from": channel + ".unique_filter_output",
                    "to": preset + "." + channel,
                }
            )
        for pin in ("output", "uv"):
            outputs[preset + "_" + pin] = preset + "." + pin
    return {
        "id": name,
        "batch_dsl": {"nodes": nodes, "connections": connections},
        "outputs": outputs,
        "color_outputs": list(outputs),
    }


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI not configured"
)
def test_shared_graph_keeps_independent_beauty_and_uv(tmp_path):
    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    cameras = {
        "front": {},
        "grazing": {"camera_xy": [0.58, 0.55], "distance": 2.3},
        "sphere": {"mesh": "sphere", "distance": 2.5},
    }
    scenes = [_scene("combined", cameras)]
    for name, camera in cameras.items():
        scenes.append(_scene(name, {name: camera}))
    _package(scenes, designer / "resources/packages", tmp_path / "views.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="views.sbs", output_dir=".")
    sat.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8
    )
    for pin in ("output", "uv"):
        images = set()
        for name in cameras:
            folder = tmp_path / "default"
            with (
                Image.open(folder / f"views_combined_{name}_{pin}.png") as batch,
                Image.open(folder / f"views_{name}_{name}_{pin}.png") as independent,
            ):
                rgb = batch.convert("RGB")
                assert (
                    ImageChops.difference(rgb, independent.convert("RGB")).getbbox()
                    is None
                )
                if name == "front" and pin == "uv":
                    # A front-facing plane still leaves a border in this preset.
                    u, v, _ = rgb.split()
                    uncovered = ImageChops.lighter(u, v).histogram()[0]
                    assert 0 < uncovered < rgb.width * rgb.height
                images.add(rgb.tobytes())
        assert len(images) == len(cameras)
