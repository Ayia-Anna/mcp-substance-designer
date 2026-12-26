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

CASES = ["wet_plaster", "rusted_steel", "moss_brick", "wet_concrete"]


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

        wet = key.startswith("wet")
        assert np.ptp(pixels("ambientocclusion", 1)) > 0, key
        mask = pixels("wet" if wet else "coverage", 1)
        assert mask.max() > 0.1 and mask.min() < 0.01, key
        rough = delta("roughness")
        assert abs(rough[mask < 0.01]).max() < 0.012, key
        assert (
            rough[mask > 0.1].mean() < -0.01
            if wet
            else rough[mask > 0.1].mean() > 0.005
        ), key
        for channel in ["basecolor", "beauty"]:
            assert np.max(abs(delta(channel))) > 0.01, (key, channel)
        if wet:
            assert np.abs(delta("height")).max() <= 1 / 255
            assert delta("basecolor")[mask > 0.8, :3].mean() < -0.01, key
            if key == "wet_plaster":
                plaster_mask = mask
            else:
                assert np.mean(abs(mask - plaster_mask)) > 0.001
        else:
            direction = -1 if key == "rusted_steel" else 1
            assert (direction * delta("height")[mask > 0.1]).mean() > 0.0001, key
            assert np.max(abs(delta("normal"))) > 0.002, key
        if key == "rusted_steel":
            assert np.max(abs(pixels("metallic", 1) + mask - 1)) < 0.01
        else:
            assert not pixels("metallic", 1).any()
