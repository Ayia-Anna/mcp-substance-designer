"""Assembly data, output aliases and channel reachability."""

from copy import deepcopy

import pytest
from sd_mcp_server.knowledge.index import Index
from sd_mcp_server.knowledge import hints
from sd_mcp_server.knowledge.plan import plan_material, reachable
from sd_mcp_server.recipes.library import prepare_recipe, recipe_detail

from scripts.check_knowledge import source


def test_finish_controls_move_both_generators_but_only_tint_varies():
    placement = {"x_amount": 8, "y_amount": 9, "position_offset": 0.32}
    controls = {f"slab.{key}": value for key, value in placement.items()}
    controls["slab.luminance_random"] = 0.35
    native = prepare_recipe("pooled_finish", controls)["batch_dsl"]
    plan = plan_material("material.painted_tile", overrides={"body": controls})
    for graph, prefix in ((native, ""), (plan["build_args"], "r1_")):
        params = {n["ref"]: n.get("params", {}) for n in graph["nodes"]}
        tint, face = params[prefix + "slab"], params[prefix + "silhouette"]
        for name, value in placement.items():
            assert tint[name] == face[name] == value
        assert tint["luminance_random"] == 0.35
        assert face["luminance_random"] == 0


def test_template_uses_ao_only_when_requested():
    usages = [
        "baseColor",
        "roughness",
        "normal",
        "metallic",
        "height",
        "ambientOcclusion",
    ]
    targets = [
        {"usage": key, "node_id": str(i), "label": key} for i, key in enumerate(usages)
    ]
    full = plan_material("material.painted_tile", output_nodes=targets)
    assert full["status"] == "ready_for_preflight" and not full["unbound"]
    summary = [
        {
            "node_id": str(i),
            "identifier": "custom" if i else key,
            "usages": [{"name": key, "components": "RGBA"}] if i else [],
        }
        for i, key in enumerate(usages)
    ]
    assert plan_material("material.painted_tile", output_nodes=summary) == full
    assert full["outputs"]["height"] in reachable(
        full["build_args"], full["outputs"]["ambientocclusion"]
    )
    assert (
        plan_material(
            "material.painted_tile",
            output_nodes={i["usage"]: i["node_id"] for i in targets},
        )
        == full
    )
    assert plan_material("assembly.wash", required_channels=["ao"])["outputs"][
        "ambientocclusion"
    ]
    legacy = plan_material("material.glazed", output_nodes=targets[:-1])
    assert legacy["status"] == "ready_for_preflight"
    assert "ambientocclusion" not in legacy["outputs"]
    for targets in (
        {"AO": "1", "ambientOcclusion": "2"},
        {"baseColor": "1", "basecolor": "1"},
        [{"id": "dead"}],
        [{"node_id": "1", "usages": ["roughness", "metallic"]}],
        [{"node_id": "1", "usages": [{"name": "metallic", "components": "B"}]}],
    ):
        with pytest.raises(ValueError):
            plan_material("material.glazed", output_nodes=targets)


def test_explicit_graph_encoding_and_substrate_strength():
    raw = plan_material("material.glazed", strength=0.4, color=[0.18, 0.5, 1.0])
    assert raw["warnings"] and raw["controls"]["graph_rgb"] == [0.18, 0.5, 1.0]
    srgb = plan_material("material.glazed", color_space="srgb", color=[0.18, 0.5, 1.0])
    assert srgb["build_args"] == raw["build_args"]
    converted = plan_material(
        "material.glazed", color_space="linear", color=[0.18, 0.5, 1.0]
    )
    assert converted["controls"]["graph_rgb"] == pytest.approx(
        [0.461356, 0.735357, 1], abs=1e-6
    )
    # A base without a tint driver must keep the user color independent of height.
    canvas = plan_material("material.film", color=[0.18, 0.5, 1.0])
    assert canvas["outputs"]["basecolor"] == "tint.unique_filter_output"
    assert not any(n["ref"] == "base_tint" for n in canvas["build_args"]["nodes"])
    with pytest.raises(ValueError):
        plan_material("material.glazed", color_space="unknown")


@pytest.mark.parametrize(
    "base,port",
    [
        ("grain_deflection", "grain"),
        ("split_terraces", "block_id"),
        ("pooled_finish", "tile_id"),
        ("fluted_courses", "palette"),
    ],
)
def test_feature_color(base, port):
    plan = plan_material("assembly.surface", base=base)
    outputs = recipe_detail(base, "summary")["outputs"]
    sources = reachable(plan["build_args"], plan["outputs"]["basecolor"])
    assert outputs[port] in sources and outputs["height"] not in sources


@pytest.mark.parametrize(
    "base,face,identity",
    [
        ("pooled_finish", "tile_mask", "tile_id"),
    ],
)
def test_masonry_uses_coverage_for_the_joint_and_identity_for_tint(base, face, identity):
    from sd_mcp_server.recipes.compose import compose_recipes

    plan = plan_material("assembly.surface", base=base)
    pins = recipe_detail(base, "summary")["outputs"]
    for channel in ("basecolor", "roughness"):
        assert pins[face] in reachable(plan["build_args"], plan["outputs"][channel])
    assert pins[identity] != pins[face]
    assert pins[identity] in reachable(plan["build_args"], plan["outputs"]["basecolor"])
    split = compose_recipes([base, "island_splits"])
    for channel in ("fracture", "remaining", "parent_value", "piece_value"):
        deps = reachable(split["batch_dsl"], split["outputs"]["r2." + channel])
        assert split["outputs"]["r1.tile_mask"] in deps
        if channel != "parent_value":
            assert split["outputs"]["r2.parent_value"] not in deps
    assert not any(n["ref"] == "r2_unit_seed" for n in split["batch_dsl"]["nodes"])


@pytest.mark.parametrize("key", ["material.glazed", "material.painted_tile"])
def test_assembled_normal_uses_final_height_without_an_idle_preview(key):
    plan = plan_material(key, normal_y="opengl")
    dsl = plan["build_args"]
    normals = [n for n in dsl["nodes"] if n["type"] == "sbs::compositing::normal"]
    ref = plan["outputs"]["normal"].split(".")[0]
    normal, = [n for n in normals if n["ref"] == ref]
    for node in normals:
        if node["ref"] != ref:
            assert node["ref"] + ".unique_filter_output" in reachable(dsl, plan["outputs"]["height"])
    assert normal["params"]["inversedy"] is True
    assert plan["outputs"]["normal"] == normal["ref"] + ".unique_filter_output"
    assert {"from": plan["outputs"]["height"], "to": normal["ref"] + ".input1"} in dsl["connections"]



def test_interior_marking_and_deposits_follow_bound_masks():
    from sd_mcp_server.recipes.compose import compose_recipes

    part = compose_recipes(["broken_contour", "pressed_borders", "interrupted_trim"])
    pins = part["outputs"]
    for channel in ("marking", "coverage", "fresh_cut"):
        deps = reachable(part["batch_dsl"], pins["r3." + channel])
        assert {pins["r1.opacity"], pins["r2.mask"]} <= deps
    run = compose_recipes(["seated_caps", "source_trails"])
    pins = run["outputs"]
    assert pins["r1.mask"] in reachable(run["batch_dsl"], pins["r2.deposit"])


@pytest.mark.parametrize("source", ["seated_caps", "cupped_lobes"])
def test_outer_band_subtracts_body_before_applying_upper_opacity(source):
    from sd_mcp_server.recipes.compose import compose_recipes

    plan = compose_recipes([source, "broken_contour", "outside_band"])
    assert plan["links"] == {"r3.mask": "r1.mask", "r3.opacity": "r2.opacity"}
    dsl, pins = plan["batch_dsl"], plan["outputs"]
    nodes = {n["ref"]: n["params"] for n in dsl["nodes"]}
    assert not {"r3_shapes", "r3_clear"} & nodes.keys()
    inputs = {edge["to"]: edge["from"] for edge in dsl["connections"]}
    assert inputs["r3_excess.destination"] == "r3_spread.unique_filter_output"
    assert inputs["r3_excess.source"] == inputs["r3_spread.input1"]
    assert nodes["r3_excess"]["blendingmode"] == 2
    assert nodes["r3_visible"]["blendingmode"] == 3
    assert nodes["r3_uncovered"]["leveloutlow"] == 1
    assert nodes["r3_uncovered"]["levelouthigh"] == 0
    raw = reachable(dsl, pins["r3.unclipped"])
    assert pins["r1.mask"] in raw and pins["r2.opacity"] not in raw
    assert {pins["r2.opacity"], pins["r3.unclipped"]} <= reachable(dsl, pins["r3.band"])


def test_preset_control_precedence_and_alternate_substrate():
    key = "material.painted_tile"
    before = plan_material(key)
    overrides = {"body": {"slab.x_amount": 10}}
    plan = plan_material(key, overrides=overrides)
    params = {n["ref"]: n["params"] for n in plan["build_args"]["nodes"]}
    assert params["r1_slab"]["x_amount"] == 10
    defaults = before["controls"]["overrides"]
    assert params["r1_slab"]["y_amount"] == defaults["body"]["slab.y_amount"]
    assert overrides == {"body": {"slab.x_amount": 10}}
    assert plan_material(key) == before
    switch = plan_material(key, base="split_terraces")
    assert switch["controls"]["overrides"] == {"brush": defaults["brush"]}
    assert all(not m.startswith("clip_") for m in switch["masks"].values())
    assert plan_material(key, detail="summary")["apply_args"].get("overrides") is None


@pytest.mark.parametrize(
    "part,field,bad",
    [
        ("material.glazed", "overrides", {"body": {"slab.x_amount": 500}}),
        ("material.glazed", "overrides", {"ink": {}}),
        ("assembly.ember", "face_masks", {"grain_deflection": "missing"}),
        ("assembly.ember", "face_masks", {"pooled_finish": "tile_mask"}),
    ],
)
def test_invalid_preset_geometry(part, field, bad):
    data, recipes = source()
    next(row for row in data["entries"] if row["id"] == part)[field] = bad
    with pytest.raises(ValueError, match="preset|coating"):
        Index(data, recipes)


def test_coating_boundaries_follow_all_active_channels():
    plan = plan_material("material.painted_tile")
    edges = {e["to"]: e["from"] for e in plan["build_args"]["connections"]}
    for name, channels in plan["mask_targets"].items():
        mask = plan["masks"][name]
        assert mask.startswith("clip_")
        assert edges[f"clip_{name}.source"] == "r1_" + recipe_detail("pooled_finish")["outputs"]["tile_mask"]
        for channel in channels:
            assert mask in reachable(plan["build_args"], plan["outputs"][channel])
    assert edges["coat_0_height.opacity"] == plan["masks"]["wash"]
    assert edges["coat_0_height.source"] == plan["masks"]["brush_relief"]


def test_brush_relief_moves_with_color_and_ink():
    data, _ = source()
    layer = next(e for e in data["entries"] if e["id"] == "assembly.wash")
    for base in layer["bases"]:
        plan = plan_material(layer["id"], base=base)
        dsl = plan["build_args"]
        params = {n["ref"]: n["params"] for n in dsl["nodes"]}
        edges = {e["to"]: e["from"] for e in dsl["connections"]}
        relief = edges["coat_0_height.source"].split(".")[0]
        assert edges[relief + ".input1"] == "r2_" + recipe_detail("broken_wash")["outputs"]["height"]
        for brush in ("warp_wash", "warp_strokes"):
            assert params[relief] == params[brush]
            assert edges[relief + ".inputintensity"] == edges[brush + ".inputintensity"]


def test_support_reference_must_exist_before_crown():
    data, recipes = source()
    layer = next(e for e in data["entries"] if e["id"] == "assembly.studded")
    crown = next(op for op in layer["signals"] if op["name"] == "crown")
    crown["add"] = "crown"
    with pytest.raises(ValueError, match="mask source"):
        Index(data, recipes)


def test_declarative_new_layer_and_validation():
    data, recipes = source()
    layer = deepcopy(next(e for e in data["entries"] if e["id"] == "assembly.wash"))
    layer.update(
        id="assembly.custom",
        face_masks={},
        layers={"variation": "pressed_borders"},
        signals=[{"name": "vein", "source": "variation.mask"}],
        coats=[{"mask": "vein", "roughness": 0.38}],
    )
    data["entries"].append(layer)
    plan = plan_material(layer["id"], library=Index(data, recipes))
    assert plan["mask_targets"] == {"vein": ["roughness"]}
    assert any(
        n["params"].get("outputcolor") == [0.38, 0.38, 0.38, 1.0]
        for n in plan["build_args"]["nodes"]
    )
    layer["signals"][0]["source"] = "variation.unknown"
    with pytest.raises(ValueError, match="mask source"):
        Index(data, recipes)


def test_local_mask_extra_outputs_and_replacement():
    data, recipes = source()
    layer = deepcopy(next(e for e in data["entries"] if e["id"] == "assembly.surface"))
    layer.update(
        id="assembly.local",
        bases=["pooled_finish"],
        signals=[{"name": "region", "source": "body.tile_mask"}],
        coats=[
            {
                "mask": "region",
                "emissive": [0.2, 0.4, 0.7],
                "translucency": 0.6,
                "height": {"source": "body.tile_id", "depth": 0.75, "mode": "replace"},
            }
        ],
    )
    layer["channels"].extend(["emissive", "translucency"])
    layer["links"].extend(["technique.light", "technique.sss"])
    data["entries"].append(layer)
    library = Index(data, recipes)
    plan = plan_material(layer["id"], library=library, strength=0.5)
    assert set(plan["mask_targets"]["region"]) == {
        "normal",
        "height",
        "emissive",
        "translucency",
    }
    nodes = {n["ref"]: n["params"] for n in plan["build_args"]["nodes"]}
    assert nodes["coat_0_height"] == {"blendingmode": 0, "opacitymult": 0.375}
    for key in ("emissive", "translucency"):
        assert nodes["base_" + key]["colorswitch"] is (key == "emissive")
        assert nodes["base_" + key]["outputcolor"] == [0, 0, 0, 1]
        assert key in plan["unbound"]
        assert plan["masks"]["region"] in reachable(
            plan["build_args"], plan["outputs"][key]
        )
    assert "sss" in plan["review_pages"]
    for bad in [
        {"emissive": [1, 0]},
        {"translucency": 2},
        {"height": None},
        {"height": {"source": "body.height"}},
        {"height": {"source": "body.height", "depth": 0.2, "mod": "replace"}},
        {"height": {"source": "body.height", "mode": "replace", "depth": -0.2}},
        {"height": {"source": "body.height", "mode": "unknown", "depth": 0.2}},
    ]:
        broken = deepcopy(data)
        broken["entries"][-1]["coats"][0].update(bad)
        with pytest.raises(ValueError):
            Index(broken, recipes)
    layer["channels"].remove("emissive")
    with pytest.raises(ValueError, match="coverage channels"):
        Index(data, recipes)


def test_emission_diagnosis_requires_intent_and_evidence():
    row = dict(
        channel="emissive",
        state="pending_binding",
        pin="emissive",
        source=True,
        signal="constant",
        stats={"max": 0},
    )
    assert "knowledge" not in hints.review({"channels": [row]})
    report = hints.review({"channels": [row]}, ["emissive"])
    assert report["knowledge"]["reasons"] == {"diagnostic.emission": "zero_signal"}
    row["stats"]["max"] = 0.8
    assert "knowledge" not in hints.review({"channels": [row]}, ["emissive"])
