import json
import os
from copy import deepcopy
from pathlib import Path

import pytest
from sd_mcp_server.catalog import NodeCatalog
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.dsl import compile_batch_plan
from sd_mcp_server.knowledge import hints
from sd_mcp_server.knowledge.index import Index, index
from sd_mcp_server.knowledge.plan import plan_material, reachable
from sd_mcp_server.protocol import BridgeRPCError
from sd_mcp_server.recipes.compose import compose_recipes
from sd_mcp_server.server import create_server

from scripts.check_knowledge import impact, source


@pytest.mark.parametrize(
    "query,expected",
    [
        ("法线凹凸反了", "diagnostic.normal"),
        ("拉丝金属高光没方向", "diagnostic.anisotropy"),
        ("墙面像发霉了", "diagnostic.mottling"),
        ("青灰色旧抹灰墙", "material.plaster"),
        ("苔藓 砖墙", "material.moss_brick"),
        ("渲染颗粒", "diagnostic.grain"),
        ("rusty metal", "material.rusted_steel"),
        ("wet concrete", "material.wet_concrete"),
        ("雨痕抹灰", "material.wet_plaster"),
        ("rain_runoff_mask", "rain_runoff_mask"),
        ("没有法线", "diagnostic.normal"),
        ("没有颗粒", "diagnostic.grain"),
        ("没有各向异性", "diagnostic.anisotropy"),
        ("no sss", "diagnostic.sss"),
        ("没有雨痕效果", "diagnostic.wet"),
        ("没有凹凸", "diagnostic.normal"),
        ("砖缝没有水泥感", "diagnostic.mortar"),
        ("分辨率变化", "diagnostic.partition"),
        ("裂缝中间凸起", "diagnostic.fracture"),
        ("double groove", "diagnostic.fracture"),
        ("border follows tear", "diagnostic.marking"),
        ("水痕悬空", "diagnostic.drip"),
        ("height banding", "diagnostic.range"),
        ("局部裂纹", "island_splits"),
        ("印边断开", "interrupted_trim"),
        ("局部流痕", "source_trails"),
        ("沿裂缝流下的雨水", "technique.wet"),
        ("熔岩裂缝", "lava_emissive_fissures"),
        ("切面错台", "diagnostic.fracture"),
        ("发光舱板", "material.control_plate"),
        ("钉帽下陷", "technique.seat"),
        ("碎屑接触", "technique.obstacle"),
        ("焦化前沿", "technique.char"),
        ("沙地风蚀", "material.sand_gravel"),
        ("浸液", "technique.contact"),
    ],
)
def test_queries(query, expected):
    assert index().search(query)["results"][0]["id"] == expected


def test_exclusion_and_filter():
    assert index().search("无缝平铺")["results"][0]["id"] == "technique.seam"
    for q in ("不要雨痕的旧抹灰", "plaster without rain", "没有雨痕抹灰墙"):
        found = index().search(q, limit=12)
        assert found["excluded"]
        assert found["results"][0]["id"] == "material.plaster"
        assert not any(
            "wet" in item["id"] or "rain" in item["id"] for item in found["results"]
        )
    assert (
        index().search(kind="recipe", channel="wet", category="effects")["total"] == 1
    )
    assert index().search(limit=1)["next_offset"] == 1
    assert index().search("NOTHING_IDENTIFIABLE")["total"] == 0


@pytest.mark.parametrize(
    "query,channel",
    [
        ("科幻面板不要发光", "emissive"),
        ("炭化木板不加自发光", "emissive"),
        ("sci-fi panels without emission", "emissive"),
        ("sci-fi panels without emissive", "emissive"),
        ("熔岩不用发光", "emissive"),
        ("裂冰表面不要透光", "translucency"),
        ("浸液颗粒不带半透明", "translucency"),
        ("cracked ice without SSS", "translucency"),
        ("cracked ice without translucency", "translucency"),
    ],
)
def test_exclusions_check_output_channels(query, channel):
    kb = index()
    found = kb.search(query, limit=12)
    assert found["excluded"] and not found["missing_signals"]
    assert found["retrieval"] == {"mode": "keyword", "reason": "constraint"}
    assert all(channel not in kb.rows[r["id"]]["channels"] for r in found["results"])
    assert not kb.search(query, channel=channel)["total"]


def test_excluded_emission_keeps_plain_panel_and_distinguishes_bloom():
    kb = index()
    plain = kb.search("科幻面板不要发光")
    assert "hull_access_panels" in {r["id"] for r in plain["results"]}
    no_bloom = kb.search("科幻面板不要光晕")
    assert "material.control_plate" in {r["id"] for r in no_bloom["results"]}
    assert not kb.search("科幻面板不要光晕", channel="glow")["total"]


@pytest.mark.parametrize(
    "query,expected",
    [
        ("no emissive", "diagnostic.emission"),
        ("没有自发光", "diagnostic.emission"),
        ("没有半透明效果", "diagnostic.sss"),
        ("no translucency", "diagnostic.sss"),
    ],
)
def test_missing_optional_channels_are_diagnoses(query, expected):
    found = index().search(query)
    assert found["missing_signals"] and not found["excluded"]
    assert found["results"][0]["id"] == expected


def test_catalog_changes_invalidate_both_indexes(tmp_path, monkeypatch):
    from sd_mcp_server.knowledge import index as catalog
    from sd_mcp_server.recipes import library

    data, recipes = source()
    materials_file = tmp_path / "materials.json"
    recipes_file = tmp_path / "recipes.json"
    monkeypatch.setattr(catalog, "DATA", materials_file)
    monkeypatch.setattr(library, "PACKAGE_RECIPES_FILE", recipes_file)
    materials_file.write_text(json.dumps(data))
    recipes_file.write_text(json.dumps({"recipes": recipes}))
    initial = index()
    assert index() is initial
    data["entries"][0]["terms"].append("changed_method")
    materials_file.write_text(json.dumps(data))
    assert index().search("changed_method")["total"] == 1
    recipes[0]["aliases"].append("changed_alias")
    recipes_file.write_text(json.dumps({"recipes": recipes}))
    assert index().search("changed_alias", kind="recipe")["total"] == 1


def test_recipe_navigation():
    kb = index()
    data, recipes = source()
    assert "recipes" not in data
    assert len(recipes) >= 40
    for r in recipes:
        row = kb.guides([r["id"]])["guides"][0]
        assert row["outputs"] == r["outputs"] and row["controls"]
        assert all(r["id"] in kb.parents[k] for k in row["links"])
    assert "material.wet_plaster" in kb.ancestors(["rain_runoff_mask"])
    assert "material.moss_brick" in kb.ancestors(["technique.cavity"])


def test_independent_scan_missing_normal_link():
    data, recipes = source()
    row = next(r for r in recipes if r["id"] == "pbr_height_to_maps")
    row["links"].remove("technique.normal")
    with pytest.raises(ValueError, match="missing DSL links.*technique.normal"):
        Index(data, recipes)


def test_renames_and_dependencies():
    previous = source()
    current = deepcopy(previous)
    old = next(r for r in previous[0]["entries"] if r["id"] == "diagnostic.normal")
    old["terms"].append("old_token")
    old["links"] = ["technique.seam"]
    old["id"] = "diagnostic.old"
    data = current[0]
    for r in data["entries"]:
        if r["id"] == "technique.seam":
            r["method"] += "!"
        if r["id"] == "diagnostic.range":
            r["method"] += " old_token"
            r["revision"] += 1
    report = impact(current, previous, files=[("other.py", "old_token")])
    assert report["revision_errors"] == ["technique.seam"]
    assert "diagnostic.old" in report["dependencies"]
    assert "old_token" in report["files_to_review"]["other.py"]
    report = impact(current, terms=["old_token"])
    assert "diagnostic.range" in report["review_candidates"]
    report = impact(
        current,
        ids=["technique.normal"],
        files=[("render", "normal_format"), ("alias", "normalformat")],
    )
    assert set(report["files_to_review"]) == {"render", "alias"}


def test_review_ignores_generic_tokens_until_explicitly_requested():
    snapshot = source()
    files = [
        ("generic.py", "height scale mask opacitymult output mode"),
        ("specific.py", "plaster_grit_mix.opacitymult"),
        ("unrelated.py", "otherplaster_grit_mix"),
    ]
    report = impact(snapshot, ids=["plaster_stucco_wall_height"], files=files)
    assert set(report["files_to_review"]) == {"specific.py"}
    assert "material.wet_plaster" in report["dependencies"]
    report = impact(snapshot, terms=["height"], files=files)
    assert report["files_to_review"] == {"generic.py": ["height"]}


@pytest.mark.parametrize("bad", ["missing", "cycle", "duplicate", "coverage", "port"])
def test_reject_broken_catalog(bad):
    data, recipes = source()
    if bad == "missing":
        data["entries"][0]["links"].append("missing")
    elif bad == "cycle":
        data["entries"][0]["links"].append(data["entries"][0]["id"])
    elif bad == "duplicate":
        data["entries"].append(data["entries"][0])
    elif bad == "coverage":
        recipes[0].pop("revision")
    else:
        next(r for r in recipes if r["id"] == "rain_runoff_mask")["outputs"].pop("wet")
    with pytest.raises(ValueError):
        Index(data, recipes)


@pytest.mark.asyncio
async def test_offline_protocol(tmp_path, monkeypatch):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path, toolsets={"inspect"}))
    monkeypatch.setattr(client, "call", lambda *a, **kw: pytest.fail("offline RPC"))

    async def call(name, **args):
        response = await mcp.call_tool(name, args)
        assert not response.is_error, response.content[0].text
        return json.loads(response.content[0].text)

    try:
        assert "sd_build_graph_batch" not in {x.name for x in await mcp.list_tools()}
        found = await call("sd_search_knowledge", query="苔藓砖墙")
        guide = (await call("sd_get_material_guide", ids=[found["results"][0]["id"]]))[
            "guides"
        ][0]
        planned = await call(
            guide["example_call"]["tool"], **guide["example_call"]["arguments"]
        )
        assert planned["id"] == "material.moss_brick"
        assert planned["dry_run"] and "build_args" not in planned
        for name, args in [
            ("sd_search_knowledge", {"limit": 13}),
            ("sd_get_material_guide", {"ids": ["unknown"]}),
            (
                "sd_plan_material",
                {"id": "material.plaster", "overrides": {"body": {"invented": 3}}},
            ),
        ]:
            raw = await mcp.call_tool(name, args)
            assert (
                raw.is_error
                and json.loads(raw.content[0].text)["error_type"] == "INVALID_PARAMS"
            )
    finally:
        client.close_all()


def test_assembly_preflight(tmp_path):
    catalog = NodeCatalog(tmp_path)
    packages = os.environ.get("SD_MCP_TEST_PACKAGES")
    if packages:
        catalog.refresh({"builtin": Path(packages)}, designer_version="15.1.3")
    for key, row in index().rows.items():
        if row["kind"] not in ("material", "assembly"):
            continue
        for body in row.get("bases", [None]):
            plan = plan_material(key, base=body)
            assert plan["status"] == "needs_wiring"
            dsl = plan["build_args"]
            for mask, targets in plan["mask_targets"].items():
                for name in targets:
                    assert plan["masks"][mask] in reachable(dsl, plan["outputs"][name])
            compiled = compile_batch_plan(
                nodes=dsl["nodes"],
                connections=dsl["connections"],
                graph_summary={
                    "nodes": [],
                    "connections": [],
                    "graph_id": "g",
                    "revision": "a",
                },
                catalog=catalog,
                frame=dsl["frame"],
                auto_layout=True,
            )
            assert compiled["valid"], (key, body, compiled["conflicts"])
            if packages:
                assert not compiled["unverified_items"]


def test_options():
    baseline = plan_material("material.wet_plaster")
    nodes = {k: str(i) for i, k in enumerate(baseline["outputs"])}
    plan = plan_material(
        "material.wet_plaster",
        output_nodes=nodes,
        normal_y="opengl",
        overrides={"body": {"plaster_grit_mix.opacity_value": 0.10}},
    )
    assert plan["status"] == "ready_for_preflight" and not plan["unbound"]
    assert plan["build_args"]["nodes"][-1]["params"]["inversedy"]
    assert (
        sum(e["to"].startswith("existing:") for e in plan["build_args"]["connections"])
        == 5
    )
    assert plan_material("material.wet_plaster") == baseline
    assert "build_args" not in plan_material("assembly.rust", detail="summary")
    unsupported = plan_material(
        "material.brushed", required_channels=["anisotropylevel"]
    )
    assert unsupported["status"] == "unsupported" and "build_args" not in unsupported
    assert unsupported["knowledge"]["ids"] == ["diagnostic.anisotropy"]
    for kw in [
        {"color": [1]},
        {"strength": 2},
        {"color": [0, 0, float("nan")]},
        {"base": "rain_runoff_mask"},
        {"output_nodes": {"normal": "1", "height": "1"}},
        {"overrides": {"oops": {}}},
        {"overrides": {"body": {"plaster_grit_mix.opacity_value": 100}}},
    ]:
        with pytest.raises((ValueError, BridgeRPCError)):
            plan_material("material.wet_plaster", **kw)


def test_preflight_existing_outputs(tmp_path):
    targets = {
        channel: str(i)
        for i, channel in enumerate(plan_material("assembly.wet")["outputs"])
    }
    dsl = plan_material("assembly.wet", output_nodes=targets)["build_args"]
    summary = {
        "graph_id": "g",
        "revision": "v1",
        "nodes": [
            {"node_id": ident, "definition_id": "sbs::compositing::output"}
            for ident in targets.values()
        ],
        "connections": [],
    }

    def validate():
        return compile_batch_plan(
            nodes=dsl["nodes"],
            connections=dsl["connections"],
            catalog=NodeCatalog(tmp_path),
            graph_summary=summary,
            auto_layout=True,
        )

    assert validate()["valid"]
    summary["connections"].append(
        {
            "from_node": "existing",
            "from_pin": "out",
            "to_node": targets["roughness"],
            "to_pin": "inputNodeOutput",
        }
    )
    assert any("already connected" in c for c in validate()["conflicts"])


def test_conditional_diagnostics():
    assert not hints.review({"channels": []}).get("knowledge")
    for expected, key in [
        ("sss", "translucency"),
        ("metallic", "metallic"),
        ("anisotropy", "anisotropylevel"),
    ]:
        r = {
            "state": "pending_binding",
            "channel": key,
            "source": True,
            "pin": key,
            "signal": "untested",
        }
        assert "knowledge" not in hints.review({"channels": [r]})
        assert (
            "unmeasured"
            in hints.review({"channels": [r]}, [expected])["knowledge"][
                "reasons"
            ].values()
        )
        r["stats"] = {"max": 0}
        r["signal"] = "constant"
        assert (
            "zero_signal"
            in hints.review({"channels": [r]}, [expected])["knowledge"][
                "reasons"
            ].values()
        )
    assert "knowledge" not in hints.texture(
        {"checks": {"tiling": {"skipped": True, "likely_seamless": False}}}
    )
    report = hints.texture(
        {"checks": {"tiling": {"likely_seamless": False}, "normal": {"valid": False}}}
    )
    assert set(report["knowledge"]["ids"]) == {"diagnostic.seam", "diagnostic.normal"}
    parts = compose_recipes(
        ["plaster_stucco_wall_height", "rain_runoff_mask", "pbr_height_to_maps"]
    )
    assert "diagnostic.wet" in hints.composition({}, parts, ["r2"])["knowledge"]["ids"]
