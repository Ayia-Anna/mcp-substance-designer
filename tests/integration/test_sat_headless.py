"""Opt-in native CLI smoke test. Set SD_MCP_TEST_DESIGNER_DIR to the Designer installation."""

import os
from pathlib import Path

import pytest
from PIL import Image

from sd_mcp_server.sat import SATBackend


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_native_cook_and_render(tmp_path):
    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    source = designer / "resources/packages/perlin_noise_1.sbs"
    backend = SATBackend(allowed_roots=[tmp_path, source.parent], sat_dir=designer)
    cooked = backend.cook_sbs_to_sbsar(sbs_path=str(source), output_dir=str(tmp_path), output_name="sample")
    assert cooked["bytes"] > 0
    rendered = backend.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"],
        output_dir=str(tmp_path),
        output_size_log2=6,
        variants=[{"name": f"seed{i}", "randomseed": i} for i in (1, 2)],
    )
    pixels = []
    for variant in rendered["variants"]:
        assert len(variant["files"]) == 1
        with Image.open(variant["files"][0]) as image:
            assert image.size == (64, 64)
            pixels.append(image.tobytes())
    assert pixels[0] != pixels[1]
