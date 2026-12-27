"""Assembly data, output aliases and channel reachability."""

from copy import deepcopy

import pytest
from sd_mcp_server.knowledge.index import Index
from sd_mcp_server.knowledge import hints
from sd_mcp_server.knowledge.plan import plan_material, reachable
from sd_mcp_server.recipes.library import recipe_detail

from scripts.check_knowledge import source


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
    full = plan_material("material.moss_brick", output_nodes=targets)
    assert full["status"] == "ready_for_preflight" and not full["unbound"]
    summary = [
        {
            "node_id": str(i),
            "identifier": "custom" if i else key,
            "usages": [{"name": key, "components": "RGBA"}] if i else [],
        }
        for i, key in enumerate(usages)
    ]
    assert plan_material("material.moss_brick", output_nodes=summary) == full
    assert full["outputs"]["height"] in reachable(
        full["build_args"], full["outputs"]["ambientocclusion"]
    )
    assert (
        plan_material(
            "material.moss_brick",
            output_nodes={i["usage"]: i["node_id"] for i in targets},
        )
        == full
    )
    assert plan_material("assembly.wet", required_channels=["ao"])["outputs"][
        "ambientocclusion"
    ]
    legacy = plan_material("material.plaster", output_nodes=targets[:-1])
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
            plan_material("material.plaster", output_nodes=targets)


def test_explicit_graph_encoding_and_substrate_strength():
    raw = plan_material("material.plaster", strength=0.4, color=[0.18, 0.5, 1.0])
    assert raw["warnings"] and raw["controls"]["graph_rgb"] == [0.18, 0.5, 1.0]
    srgb = plan_material("material.plaster", color_space="srgb", color=[0.18, 0.5, 1.0])
    assert srgb["build_args"] == raw["build_args"]
    converted = plan_material(
        "material.plaster", color_space="linear", color=[0.18, 0.5, 1.0]
    )
    assert converted["controls"]["graph_rgb"] == pytest.approx(
        [0.461356, 0.735357, 1], abs=1e-6
    )
    assert not any(n["ref"] == "base_tint" for n in raw["build_args"]["nodes"])
    with pytest.raises(ValueError):
        plan_material("material.plaster", color_space="unknown")


@pytest.mark.parametrize(
    "base,port",
    [
        ("poured_concrete_wall_height", "mottling"),
        ("wood_planks_height", "grain"),
        ("stone_wall_blocks_height", "block_id"),
        ("cobblestone_paving_height", "id_mask"),
        ("brick_wall_height", "brick_face"),
        ("brick_wall_height", "brick_id"),
    ],
)
def test_feature_color(base, port):
    plan = plan_material("assembly.surface", base=base)
    outputs = recipe_detail(base, "summary")["outputs"]
    sources = reachable(plan["build_args"], plan["outputs"]["basecolor"])
    assert outputs[port] in sources and outputs["height"] not in sources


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
    switch = plan_material(key, base="paper_handmade_pulp")
    assert switch["controls"]["overrides"] == {"brush": defaults["brush"]}
    assert all(not m.startswith("clip_") for m in switch["masks"].values())
    assert plan_material(key, detail="summary")["apply_args"].get("overrides") is None


@pytest.mark.parametrize(
    "part,field,bad",
    [
        ("material.wood", "overrides", {"body": {"plank_tiles.x_amount": 500}}),
        ("material.wood", "overrides", {"ink": {}}),
        ("assembly.ember", "face_masks", {"wood_planks_height": "missing"}),
        ("assembly.ember", "face_masks", {"pooled_finish": "tile_mask"}),
    ],
)
def test_invalid_preset_geometry(part, field, bad):
    data, recipes = source()
    next(row for row in data["entries"] if row["id"] == part)[field] = bad
    with pytest.raises(ValueError, match="preset|coating"):
        Index(data, recipes)


@pytest.mark.parametrize(
    "base", ["wood_planks_height", "grain_deflection", "wood_bark_height"]
)
def test_ink_follows_the_actual_substrate(base):
    plan = plan_material("assembly.pen_grain", base=base)
    assert plan["links"] == {"lines.grain": "body.grain"}
    assert not any(n["ref"] == "r2_seed_fibers" for n in plan["build_args"]["nodes"])
    grain = "r1_" + recipe_detail(base)["outputs"]["grain"]
    for mask in plan["masks"].values():
        assert grain in reachable(plan["build_args"], mask)


def test_coating_boundaries_follow_all_active_channels():
    for name in ("burnt_wood", "chipped_enamel", "painted_tile", "painted_cement"):
        plan = plan_material("material." + name)
        for name, channels in plan["mask_targets"].items():
            mask = plan["masks"][name]
            assert mask.startswith("clip_")
            for channel in channels:
                assert mask in reachable(plan["build_args"], plan["outputs"][channel])


def test_declarative_new_layer_and_validation():
    data, recipes = source()
    layer = deepcopy(next(e for e in data["entries"] if e["id"] == "assembly.wet"))
    layer.update(
        id="assembly.custom",
        layers={"variation": "marble_vein_inlay"},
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
        bases=["brick_wall_height"],
        signals=[{"name": "region", "source": "body.brick_face"}],
        coats=[
            {
                "mask": "region",
                "emissive": [0.2, 0.4, 0.7],
                "translucency": 0.6,
                "height": {"source": "body.brick_id", "depth": 0.75, "mode": "replace"},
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
