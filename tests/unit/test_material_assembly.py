"""Assembly data, output aliases and channel reachability."""

from copy import deepcopy

import pytest
from sd_mcp_server.knowledge.index import Index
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
