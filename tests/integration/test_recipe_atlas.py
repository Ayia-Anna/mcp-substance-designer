"""Opt-in native preview of grayscale library-node recipes, independent of Designer UI."""

import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image, ImageStat

from sd_mcp_server.sat import SATBackend
from scripts.recipe_previews import _package


def render(designer, work):
    catalog = Path(__file__).resolve().parents[2] / "knowledge/material-recipes/recipes.json"
    recipes = [
        r
        for r in json.loads(catalog.read_text(encoding="utf8"))["recipes"]
        if all(n["type"].startswith("library://builtin/") for n in r["batch_dsl"]["nodes"])
    ]
    _package(recipes, designer / "resources/packages", work / "atlas.sbs")
    sat = SATBackend(allowed_roots=[work], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)
    return recipes


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_native_recipe_outputs(tmp_path):
    recipes = render(Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"]), tmp_path)
    assert len(recipes) >= 20
    for recipe in recipes:
        for port in recipe["outputs"]:
            path = tmp_path / "default" / f"atlas_{recipe['id']}_{port}.png"
            with Image.open(path) as image:
                assert image.size == (256, 256)
                assert image.mode in {"L", "I;16"}, path.name
                pixels = image.point(lambda v: v / 256).convert("L") if image.mode == "I;16" else image
                assert ImageStat.Stat(pixels).stddev[0] > 1.0, path.name


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_PACKAGES"), reason="Designer library not configured")
def test_recipe_dropdown_values():
    from sd_mcp_server.recipes import load_recipe_catalog

    packages = Path(os.environ["SD_MCP_TEST_PACKAGES"])
    for recipe in load_recipe_catalog()["recipes"]:
        for node in recipe["batch_dsl"]["nodes"]:
            if not node["type"].startswith("library://builtin/"):
                continue
            path, graph_id = node["type"].split("/")[-1].split("#")
            definition = next(
                g
                for g in ET.parse(packages / path).findall("content/graph")
                if g.find("identifier").get("v") == graph_id
            )
            for param in definition.findall("paraminputs/paraminput"):
                key = param.find("identifier").get("v")
                if key not in node["params"]:
                    continue
                for option in param.findall("defaultWidget/options/option"):
                    if option.find("name").get("v") == "parameters":
                        # The first entry is a default index. Stored values alternate with labels.
                        values = option.find("value").get("v").split(";")[1::2]
                        assert str(node["params"][key]) in values, (recipe["id"], node["ref"], key)


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_native_composed_recipes(tmp_path):
    from scripts.recipe_previews import render as render_samples
    from sd_mcp_server.recipes.compose import compose_recipes
    from sd_mcp_server.recipes.thumbnail import DIRECTORY
    from PIL import ImageChops

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    for recipe, image in render_samples(designer, tmp_path):
        with Image.open(DIRECTORY / (recipe["id"] + ".png")) as expected:
            assert ImageStat.Stat(image).stddev[0] > 1, recipe["id"]
            assert ImageStat.Stat(ImageChops.difference(image, expected)).mean[0] < 5, recipe["id"]
    graphs = []
    for rid, parts, port in [
        ("scales", ["dragon_scale_armor", "atlas_contour_lines"], "r2.ink"),
        ("brick", ["brick_wall_height", "pbr_height_to_maps"], "r2.roughness"),
        ("moss", ["brick_wall_height", "surface_dirt_cavity_mask", "moss_patch_clusters"], "r3.mask"),
    ]:
        recipe = compose_recipes(parts)
        graphs.append(
            {"id": rid, "batch_dsl": recipe["batch_dsl"], "outputs": {"result": recipe["outputs"][port]}}
        )
    work = tmp_path / "composed"
    work.mkdir()
    _package(graphs, designer / "resources/packages", work / "atlas.sbs")
    sat = SATBackend(allowed_roots=[work], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)
    for graph in graphs:
        with Image.open(work / "default" / f"atlas_{graph['id']}_result.png") as image:
            pixels = image.point(lambda v: v / 256).convert("L") if image.mode == "I;16" else image
            assert ImageStat.Stat(pixels).stddev[0] > 1, graph["id"]


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_normal_direction_in_native_designer(tmp_path):
    import numpy as np
    from sd_mcp_server.recipes.compose import compose_recipes

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    graphs = []
    for name, flip in (("dx", False), ("gl", True)):
        recipe = compose_recipes(["brick_wall_height", {
            "recipe_id":"pbr_height_to_maps", "overrides":{"normal_from_height.inversedy":flip}
        }])
        graphs.append(dict(id=name, batch_dsl=recipe["batch_dsl"],
                           outputs={"normal":recipe["outputs"]["r2.normal"]}, color_outputs=["normal"]))
    _package(graphs, designer / "resources/packages", tmp_path / "atlas.sbs")
    root = ET.parse(tmp_path / "atlas.sbs")
    flags = [p.find("paramValue/constantValueBool").get("v") for p in root.findall(".//parameter")
             if p.find("name").get("v")=="inversedy"]
    assert flags == ["0","1"]
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=9)
    def rgb(name):
        with Image.open(tmp_path / "default" / f"atlas_{name}_normal.png") as im:
            return np.asarray(im.convert("RGB"), dtype=np.int16)
    dx, gl = rgb("dx"), rgb("gl")
    assert dx[...,1].std()>1
    assert np.max(np.abs(dx[...,[0,2]]-gl[...,[0,2]]))<=1
    assert np.max(np.abs(dx[...,1]+gl[...,1]-255))<=1
