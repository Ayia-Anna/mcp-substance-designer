"""Opt-in native preview of grayscale recipes, independent of Designer UI."""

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
        if not {"normal", "basecolor"}.intersection(r["outputs"])
        and not any(port.get("required") for port in r.get("inputs", {}).values())
    ]
    _package(recipes, designer / "resources/packages", work / "atlas.sbs")
    sat = SATBackend(allowed_roots=[work], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)
    return recipes


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_native_recipe_outputs(tmp_path):
    import numpy as np

    recipes = render(Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"]), tmp_path)
    assert {r["id"] for r in recipes} >= {"island_splits", "source_trails", "pooled_finish"}
    for recipe in recipes:
        for port in recipe["outputs"]:
            path = tmp_path / "default" / f"atlas_{recipe['id']}_{port}.png"
            with Image.open(path) as image:
                assert image.size == (256, 256)
                assert image.mode in {"L", "I;16"}, path.name
                pixels = image.point(lambda v: v / 256).convert("L") if image.mode == "I;16" else image
                assert ImageStat.Stat(pixels).stddev[0] > 1.0, path.name


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_surface_registration_and_variation(tmp_path):
    import numpy as np
    from sd_mcp_server.knowledge.plan import plan_material
    from sd_mcp_server.recipes.library import recipe_detail

    graphs = []
    pairs = [("glazed", "painted_tile"), ("scarp", "painted_rock")]
    for pair in pairs:
        for key in pair:
            plan = plan_material("material." + key)
            graphs.append(dict(id=key, batch_dsl=plan["build_args"], outputs={"height": plan["outputs"]["height"]}))
    plan = plan_material("material.painted_tile")
    ports = recipe_detail("pooled_finish")["outputs"]
    graphs.append(dict(id="glaze", batch_dsl=plan["build_args"],
                       outputs={"face": "r1_" + ports["tile_mask"], **plan["masks"]}))
    plan = plan_material("material.burnt_wood")
    graphs.append(dict(id="ember", batch_dsl=plan["build_args"], outputs=plan["masks"]))
    for strength in (0, 1):
        plan = plan_material("material.chipped_enamel", strength=strength)
        graphs.append(dict(
            id=f"paint{strength}", batch_dsl=plan["build_args"],
            outputs={"height": plan["outputs"]["height"], "bubble": plan["masks"]["bubble"]},
        ))
    for x, y in ((4, 7), (9, 5)):
        plan = plan_material("material.control_plate", overrides={"body": {
            "partitions.x_amount": x, "partitions.y_amount": y,
        }})
        graphs.append(dict(id=f"panels{x}", batch_dsl=plan["build_args"], outputs=plan["masks"]))

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    _package(graphs, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)

    def read(name, role):
        with Image.open(tmp_path / "default" / f"atlas_{name}_{role}.png") as im:
            return np.asarray(im, dtype=float) / (65535 if im.mode.startswith("I") else 255)

    for first, second in pairs:
        heights = [read(name, "height").ravel() for name in (first, second)]
        assert abs(np.corrcoef(*heights)[0, 1]) < 0.9, (first, second)
    relief = read("paint1", "height")
    delta = relief - read("paint0", "height")
    assert relief.max() < 0.99
    assert delta.min() < -0.01 and delta[read("paint1", "bubble") > 0.1].max() > 0.005
    joints = read("glaze", "face") == 0
    assert 0 < joints.mean() < 0.5
    for role in ("wash", "strokes"):
        field = read("glaze", role)
        assert field.max() > 0.1 and field[joints].max() == 0, role
    assert (read("ember", "fire") <= read("ember", "edge") + 0.004).all()
    for x, y in ((4, 7), (9, 5)):
        strip = read(f"panels{x}", "strip") > 0.5
        assert not (strip & (read(f"panels{x}", "gasket") > 0.5)).any()
        # Every panel has two interior light bars, including at non-default counts.
        for row in np.array_split(strip, y):
            for cell in np.array_split(row, x, axis=1):
                occupied = cell.any(axis=0)
                assert np.count_nonzero(np.diff(occupied)) == 4


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_native_coverage_and_independent_tint(tmp_path):
    import numpy as np
    from sd_mcp_server.knowledge.plan import plan_material
    from sd_mcp_server.recipes.library import prepare_recipe

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    graphs = [prepare_recipe(name, {}) for name in ("broken_contour", "scattered_chips", "stitch_turns")]
    for i, amount in enumerate((0.0, 0.35)):
        finish = prepare_recipe("pooled_finish", {
            "slab.x_amount": 8, "slab.y_amount": 9, "slab.position_offset": 0.32,
            "slab.luminance_random": amount,
        })
        graphs.append(dict(finish, id=f"finish{i}"))
    plan = plan_material("assembly.thread_fill", base="loop_pile_relief")
    cloth = next(
        e["from"] for e in plan["build_args"]["connections"] if e["to"] == "coat_0_height.destination"
    )
    graphs.append(dict(id="sewn", batch_dsl=plan["build_args"], outputs={
        "cloth": cloth, "height": plan["outputs"]["height"], "mask": plan["masks"]["pattern"],
        "profile": "r2_" + graphs[2]["outputs"]["profile"],
    }))
    # A common grayscale displacement field must preserve RGB on the color branch.
    plan = plan_material("material.painted_tile")
    dsl = plan["build_args"]
    for role in ("height", "basecolor"):
        dsl["nodes"].append(dict(
            ref=role + "_warp", type="sbs::compositing::directionalwarp",
            params={"intensity": 7.0, "warpangle": 0.25},
        ))
        dsl["connections"].extend([
            {"from": plan["outputs"][role], "to": role + "_warp.input1"},
            {"from": plan["outputs"]["roughness"], "to": role + "_warp.inputintensity"},
        ])
    graphs.append(dict(
        id="warp", batch_dsl=dsl, color_outputs=["basecolor"],
        outputs={role: role + "_warp.unique_filter_output" for role in ("height", "basecolor")},
    ))
    supports = ("loop_pile_relief",)
    for body in supports:
        plan = plan_material("assembly.studded", base=body)
        graphs.append(dict(
            id=body, batch_dsl=plan["build_args"],
            outputs={"height": plan["outputs"]["height"], "head": plan["masks"]["head"],
                     "support": plan["masks"]["support"], "rim": plan["masks"]["seat"],
                     "body": "r1_" + prepare_recipe(body, {})["outputs"]["height"]},
        ))
    _package(graphs, designer / "resources/packages", tmp_path / "coverage.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="coverage.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)

    def field(name, role):
        with Image.open(tmp_path / "default" / f"coverage_{name}_{role}.png") as im:
            return np.asarray(im, dtype=float) / (65535 if im.mode.startswith("I") else 255)

    for role in ("tile_mask", "center", "height", "roughness"):
        np.testing.assert_array_equal(field("finish0", role), field("finish1", role))
    assert np.abs(field("finish0", "tile_id") - field("finish1", "tile_id")).max() > 0.1
    opacity, core, rim, relief = (field("broken_contour", k) for k in ("opacity", "core", "rim", "height"))
    np.testing.assert_allclose(core + rim, opacity, atol=0.005)
    assert np.abs(relief[opacity == 0] - 0.5).max() < 0.003
    assert (field("scattered_chips", "mask") <= field("scattered_chips", "zone")).all()
    profile, mask, height = (field("stitch_turns", k) for k in ("profile", "mask", "height"))
    np.testing.assert_allclose(profile * mask, height, atol=0.005)
    cloth, profile, mask, height = (field("sewn", k) for k in ("cloth", "profile", "mask", "height"))
    assert ((mask > 0.12) & (mask < 0.55)).any()
    np.testing.assert_allclose(cloth + (profile - cloth) * mask * 0.8, height, atol=0.01)
    assert field("warp", "height").ndim == 2
    rgb = field("warp", "basecolor")
    assert rgb.ndim == 3 and np.ptp(rgb[:, :, :3], axis=2).mean() > 0.01
    assert rgb[:, :, :3].std(axis=(0, 1)).min() > 0.01
    for body in supports:
        cap = field(body, "head") > 0.99
        lift = field(body, "height") - field(body, "support")
        assert cap.any() and 0.1 < lift[cap].min() < lift[cap].max() < 0.3
        assert field(body, "height")[cap].max() < 0.99
        seat = (field(body, "rim") > 0.5) & (field(body, "head") == 0)
        assert seat.any() and (field(body, "height") - field(body, "body"))[seat].max() < 0


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_island_shift_keeps_external_grain_in_gaps(tmp_path):
    import numpy as np
    from sd_mcp_server.recipes.compose import compose_recipes

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    graphs = []
    for name, controls in [
        ("still", {"offset.intensity": 0.0}),
        ("half", {"apply.opacitymult": 0.5}),
        ("full", {}),
        ("nearby", {"offset.intensity": 0.28}),
        ("far", {"offset.intensity": 0.85}),
    ]:
        result = compose_recipes([
            "seated_caps", "grain_deflection",
            {"recipe_id": "island_shift", "overrides": controls},
        ])
        assert result["links"] == {"r3.mask": "r1.mask", "r3.grain": "r2.grain"}
        pins = result["outputs"]
        outputs = {"shifted": pins["r3.grain"]}
        if name == "full":
            outputs.update(source=pins["r2.grain"], region=pins["r1.mask"], mask=pins["r3.mask"])
        graphs.append(dict(id=name, batch_dsl=result["batch_dsl"], outputs=outputs))
    _package(graphs, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=9)

    def read(name):
        with Image.open(tmp_path / "default" / f"atlas_{name}.png") as image:
            return np.asarray(image, dtype=float) / (65535 if image.mode.startswith("I") else 255)

    source, mask, shifted = map(read, ("full_source", "full_mask", "full_shifted"))
    np.testing.assert_allclose(mask, np.clip((read("full_region") - 0.48) / 0.04, 0, 1), atol=0.006)
    assert np.any(mask == 0) and np.any(mask == 1)
    np.testing.assert_allclose(read("still_shifted"), source, atol=0.005)
    np.testing.assert_allclose(read("half_shifted"), (source + shifted) / 2, atol=0.005)
    for other in (source, read("nearby_shifted"), read("far_shifted")):
        np.testing.assert_allclose(shifted[mask == 0], other[mask == 0], atol=0.005)
        assert np.abs(shifted - other)[mask == 1].mean() > 0.001


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_local_finish_weights_on_external_fields(tmp_path):
    import numpy as np
    from sd_mcp_server.recipes.compose import compose_recipes

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    polish = compose_recipes(
        ["pooled_finish", "seated_caps", "crest_polish"], links={"r3.height": "r1.height"}
    )
    half_cut = {"recipe_id": "through_cut", "overrides": {"opening.levelouthigh": 0.5}}
    cut = compose_recipes(["banded_stock", "broken_contour", half_cut], links={"r3.height": "r2.height"})
    graphs = []
    for key, recipe, ports in [
        ("finish", polish, ["r1.height", "r1.roughness", "r2.mask", "r3.wear", "r3.roughness"]),
        ("cut", cut, ["r2.height", "r2.opacity", "r1.fracture", "r3.coverage", "r3.height"]),
    ]:
        outputs = {port.replace(".", "_"): recipe["outputs"][port] for port in ports}
        if key == "finish":
            outputs["mean"] = "r3_average.unique_filter_output"
        graphs.append(dict(id=key, batch_dsl=recipe["batch_dsl"], outputs=outputs))
    _package(graphs, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=9)

    def read(name):
        with Image.open(tmp_path / "default" / f"atlas_{name}.png") as image:
            return np.asarray(image, dtype=float) / (65535 if image.mode.startswith("I") else 255)

    peak = np.clip((read("finish_r1_height") - read("finish_mean")) / 0.086, 0, 1)
    wear = read("finish_r3_wear")
    mask = read("finish_r2_mask")
    assert wear.max() > 0.1 and np.all(wear[mask == 0] == 0)
    np.testing.assert_allclose(wear, peak * mask, atol=0.005)
    rough = read("finish_r1_roughness")
    np.testing.assert_allclose(read("finish_r3_roughness"), rough * (1 - 0.36 * wear), atol=0.005)
    opacity, opening = read("cut_r2_opacity"), 0.5 * read("cut_r1_fracture")
    assert np.any((opacity > 0.1) & (opening > 0.1) & (opening < 0.9))
    np.testing.assert_allclose(read("cut_r3_coverage"), opacity * (1 - opening), atol=0.005)
    height = read("cut_r2_height")
    np.testing.assert_allclose(read("cut_r3_height"), np.maximum(height - 0.11 * opening, 0), atol=0.005)


@pytest.mark.skipif(not os.getenv("SD_MCP_TEST_DESIGNER_DIR"), reason="Designer CLI fixture not configured")
def test_coverage_limits_and_partition_stability(tmp_path):
    import numpy as np
    from sd_mcp_server.recipes.compose import compose_recipes
    from sd_mcp_server.recipes.library import prepare_recipe

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    split = compose_recipes(["pooled_finish", "island_splits"])
    outputs = split["outputs"]
    trim = compose_recipes(["broken_contour", "pressed_borders", "interrupted_trim"])
    runoff = compose_recipes(["pressed_borders", "source_trails"])
    edge = compose_recipes(["seated_caps", "broken_contour", "outside_band"])
    longer = prepare_recipe("source_trails", {"reach.height_scale": 0.05})
    longer["id"] = "longer"
    graphs = [
        dict(
            id="selection",
            batch_dsl=split["batch_dsl"],
            outputs={
                "unit": outputs["r1.tile_mask"],
                "height": outputs["r1.height"],
                "parent": outputs["r2.parent_value"],
                "cut": outputs["r2.fracture"],
                "left": outputs["r2.remaining"],
            },
        ),
        dict(
            id="trim",
            batch_dsl=trim["batch_dsl"],
            outputs={
                "original": trim["outputs"]["r1.opacity"],
                **{k: trim["outputs"]["r3." + k] for k in ("coverage", "marking", "fresh_cut")},
            },
        ),
        dict(
            id="runoff",
            batch_dsl=runoff["batch_dsl"],
            outputs={
                "original": runoff["outputs"]["r1.mask"],
                "source": runoff["outputs"]["r2.emitter"],
                "deposit": runoff["outputs"]["r2.deposit"],
            },
        ),
        dict(
            id="outside",
            batch_dsl=edge["batch_dsl"],
            outputs={
                "body": edge["outputs"]["r1.mask"],
                "cover": edge["outputs"]["r2.opacity"],
                "spread": "r3_spread.unique_filter_output",
                "raw": edge["outputs"]["r3.unclipped"],
                "visible": edge["outputs"]["r3.band"],
            },
        ),
        prepare_recipe("source_trails", {}),
        longer,
    ]
    _package(graphs, designer / "resources/packages", tmp_path / "atlas.sbs")
    sat = SATBackend(allowed_roots=[tmp_path], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    values = []
    for power in (9, 10):
        target = tmp_path / str(power)
        target.mkdir()
        sat.render_sbsar_variants(
            sbsar_path=cooked["output_sbsar"], output_dir=str(target), output_size_log2=power
        )

        def read(name):
            with Image.open(target / "default" / f"atlas_{name}.png") as image:
                return np.asarray(image, dtype=float) / (65535 if image.mode.startswith("I") else 255)

        unit = read("selection_unit")
        cut, left = read("selection_cut"), read("selection_left")
        assert cut.max() > 0.5 and left.max() > 0.5
        assert np.any((unit > 0.1) & (unit < 0.9))
        assert np.max(cut[unit < 0.1]) < 0.01
        # Soft pixels at the joint must retain their original coverage too.
        assert np.max(np.abs(cut + left - unit)) < 0.005
        parent = read("selection_parent")
        values.append((unit, parent))
        # Sampling a tint must not confine cuts to the brightest units.
        assert np.any((cut > 0.5) & (parent < 0.5) & (unit > 0.99))
        core = (unit > 0.99)
        low, high = np.percentile(read("selection_height")[core], [5, 95])
        assert high - low > 0.01

        original = read("trim_original")
        coverage = read("trim_coverage")
        assert np.any((original > 0.1) & (original < 0.9))
        assert np.max(coverage - original) < 0.005
        marking, fresh = read("trim_marking"), read("trim_fresh_cut")
        assert min(marking.max(), fresh.max()) > 0.1
        assert np.max(marking + fresh - coverage) < 0.005
        source = read("runoff_original")
        assert np.max(np.abs(read("runoff_source") - source)) < 0.005
        trail = read("runoff_deposit")
        assert trail.max() > 0.1 and np.max(trail + source) < 1.005
        assert read("longer_deposit").mean() > read("source_trails_deposit").mean() + 0.001

        body, cover = read("outside_body"), read("outside_cover")
        raw = np.maximum(read("outside_spread") - body, 0)
        visible = read("outside_visible")
        assert np.any((raw > 0.05) & (cover > 0.1) & (cover < 0.9))
        assert visible.max() > 0.1 and visible[body == 1].max() == 0
        assert np.max(np.abs(read("outside_raw") - raw)) < 0.005
        assert np.max(np.abs(visible - 0.8 * raw * (1 - cover))) < 0.005

    (u, ids), (large_u, large_ids) = values
    interior = (u > 0.99) & (large_u.reshape(512, 2, 512, 2).min((1, 3)) > 0.99)
    down = large_ids.reshape(512, 2, 512, 2).mean((1, 3))
    assert interior.mean() > 0.4
    assert np.mean(np.abs(ids[interior] - down[interior])) < 0.05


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
        ("split", ["pooled_finish", "island_splits"], "r2.fracture"),
        ("trails", ["seated_caps", "source_trails"], "r2.deposit"),
        ("trim", ["broken_contour", "pressed_borders", "interrupted_trim"], "r3.marking"),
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
    from sd_mcp_server.knowledge.plan import plan_material

    designer = Path(os.environ["SD_MCP_TEST_DESIGNER_DIR"])
    graphs = []
    for name, flip in (("dx", False), ("gl", True)):
        recipe = plan_material("material.glazed", normal_y="opengl" if flip else "directx")
        graphs.append(dict(id=name, batch_dsl=recipe["build_args"],
                           outputs={"normal": recipe["outputs"]["normal"]}, color_outputs=["normal"]))
    _package(graphs, designer / "resources/packages", tmp_path / "atlas.sbs")
    root = ET.parse(tmp_path / "atlas.sbs")
    # A composed graph may offer several normals. Follow the exported pin.
    flags = {}
    for graph in root.findall("content/graph"):
        nodes = {n.find("uid").get("v"): n for n in graph.findall("compNodes/compNode")}
        bridge, = [n for n in nodes.values() if n.find("compImplementation/compOutputBridge") is not None]
        source = bridge.find("connections/connection/connRef").get("v")
        flag, = [
            p.find("paramValue/constantValueBool").get("v")
            for p in nodes[source].findall(".//parameter")
            if p.find("name").get("v") == "inversedy"
        ]
        flags[graph.find("identifier").get("v")] = flag
    assert flags == {"dx": "0", "gl": "1"}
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
