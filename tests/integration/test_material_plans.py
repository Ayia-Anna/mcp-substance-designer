"""Exercise all six template endpoints in isolated Designer graphs."""

import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from sd_mcp_bridge.handlers.material import RENDER_URI, lighting_setup, settings
from sd_mcp_server.knowledge.plan import plan_material
from sd_mcp_server.sat import SATBackend

from scripts.recipe_previews import _package

CASES = ["painted_tile", "needlework", "chipped_enamel", "studded_cloth"]


def render_plans(root, designer):
    graphs = []
    for key in CASES:
        for strength in (0, 1):
            plan = plan_material(
                "material." + key,
                strength=strength,
                required_channels=["ambientOcclusion"],
            )
            dsl = plan["build_args"]
            options = {"diffuse_samples": 128, "displacement": 0}
            params = settings(options)
            _, uri, light = lighting_setup(options, {}, params)
            dsl["nodes"].extend(
                [
                    {"ref": "studio", "type": uri, "params": light},
                    {"ref": "render", "type": RENDER_URI, "params": params},
                ]
            )
            dsl["connections"].append(
                {"from": "studio.output", "to": "render.environment_map"}
            )
            for channel, source in plan["outputs"].items():
                pin = "ambient_occlusion" if channel == "ambientocclusion" else channel
                dsl["connections"].append({"from": source, "to": "render." + pin})
            graphs.append(
                {
                    "id": key + str(strength),
                    "batch_dsl": dsl,
                    "outputs": dict(
                        plan["outputs"], **plan["masks"], beauty="render.output"
                    ),
                    "color_outputs": ["normal", "basecolor", "beauty"],
                }
            )
    _package(graphs, designer / "resources/packages", root / "atlas.sbs")
    sat = SATBackend(allowed_roots=[root], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8
    )


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI not configured"
)
def test_native_layer_response(tmp_path):
    render_plans(tmp_path, Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"]))
    for key in CASES:

        def pixels(channel, strength, key=key):
            with Image.open(
                tmp_path / "default" / f"atlas_{key}{strength}_{channel}.png"
            ) as image:
                return np.array(image, dtype=float) / (
                    65535 if image.mode.startswith("I") else 255
                )

        def delta(channel):
            return pixels(channel, 1) - pixels(channel, 0)

        assert np.ptp(pixels("ambientocclusion", 1)) > 0, key
        for channel in ("beauty", "basecolor", "roughness", "height", "normal"):
            assert np.abs(delta(channel)).max() > 0.001, (key, channel)
        if key == "chipped_enamel":
            assert np.max(np.abs(delta("metallic"))) > 0.5
            assert np.max(pixels("metallic", 1) + pixels("oxide", 1)) < 1.01
        elif key == "studded_cloth":
            assert np.max(abs(pixels("metallic", 1) - pixels("head", 1))) < 0.01
        else:
            assert not pixels("metallic", 1).any()
            active = pixels("pattern" if key == "needlework" else "wash", 1)
            if key == "painted_tile":
                active = np.maximum(active, pixels("strokes", 1))
            assert active.max() > 0.1 and active.min() < 0.01
            assert abs(delta("roughness")[active < 0.01]).max() < 0.012
