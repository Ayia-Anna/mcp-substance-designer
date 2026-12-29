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
        ("渲染颗粒", "diagnostic.grain"),
        ("石材亮斑", "diagnostic.grain"),
        ("白点太均匀", "diagnostic.grain"),
        ("uniform speckles", "diagnostic.grain"),
        ("表面白点跟着光源移动", "diagnostic.grain"),
        ("specular glints", "diagnostic.grain"),
        ("矿粒亮点", "technique.grain"),
        ("颗粒疏密", "technique.grain"),
        ("mineral flecks", "technique.grain"),
        ("rusty metal", "technique.oxidation"),
        ("掉漆钢板", "material.chipped_enamel"),
        ("绣花布料", "material.needlework"),
        ("木结", "material.knots"),
        ("釉面", "material.glazed"),
        ("陶瓷釉面", "material.glazed"),
        ("针织", "material.wool"),
        ("断笔着色", "assembly.wash"),
        ("焦炭木头", "material.burnt_wood"),
        ("裂冰表面", "material.ice"),
        ("source_trails", "source_trails"),
        ("没有法线", "diagnostic.normal"),
        ("没有颗粒", "diagnostic.grain"),
        ("没有各向异性", "diagnostic.anisotropy"),
        ("no sss", "diagnostic.sss"),
        ("没有雨痕效果", "diagnostic.wet"),
        ("没有凹凸", "diagnostic.normal"),
        ("砖缝没有水泥感", "diagnostic.mortar"),
        ("分辨率变化", "diagnostic.partition"),
        ("裂缝中间凸起", "diagnostic.fracture"),
        ("裂纹", "technique.fracture"),
        ("natural cracks", "technique.fracture"),
        ("闭合裂缝", "technique.fracture"),
        ("分片线变沟", "diagnostic.fracture"),
        ("裂纹左右等高", "diagnostic.fracture"),
        ("只有个别裂段有错台", "diagnostic.fracture"),
        ("裂缝变成大洞", "diagnostic.opening"),
        ("crack too wide", "diagnostic.opening"),
        ("裂缝宽度验收", "diagnostic.opening"),
        ("内裂纹", "buried_fractures"),
        ("不要裂纹，只做局部崩角", "technique.erosion"),
        ("double groove", "diagnostic.fracture"),
        ("裂口像刀切", "diagnostic.fracture"),
        ("裂纹宽窄变化", "diagnostic.fracture"),
        ("variable crack width", "diagnostic.fracture"),
        ("主次裂纹", "technique.erosion"),
        ("跨块主裂", "technique.erosion"),
        ("块内短裂纹", "technique.erosion"),
        ("单侧崩口", "technique.erosion"),
        ("one-sided chipping", "technique.erosion"),
        ("浅坑像噪点", "diagnostic.grain"),
        ("只有颗粒没有起伏", "diagnostic.grain"),
        ("自然浅坑", "technique.relief"),
        ("shallow pits", "technique.relief"),
        ("人字铺贴", "technique.cells"),
        ("人字砖", "technique.cells"),
        ("herringbone", "technique.cells"),
        ("border follows tear", "diagnostic.marking"),
        ("水痕悬空", "diagnostic.drip"),
        ("height banding", "diagnostic.range"),
        ("局部裂纹", "island_splits"),
        ("印边断开", "interrupted_trim"),
        ("局部流痕", "source_trails"),
        ("外侧接触带", "outside_band"),
        ("凸点磨亮", "crest_polish"),
        ("贯穿开口", "through_cut"),
        ("分块错纹", "island_shift"),
        ("软边漏金属", "diagnostic.metal"),
        ("soft mask overlap", "technique.mask"),
        ("法线缩小后变平", "diagnostic.normal"),
        ("图案缺块", "diagnostic.partition"),
        ("预览有导出没有", "diagnostic.binding"),
        ("水位漂移", "diagnostic.wet"),
        ("砖缝太宽", "diagnostic.mortar"),
        ("石块粘连", "diagnostic.mortar"),
        ("砖边倒角", "technique.relief"),
        ("不要崩边只想倒圆角", "technique.relief"),
        ("砖边看起来像被啃过一样", "diagnostic.mortar"),
        ("弧边放射纹", "technique.style_plane"),
        ("砖块崩边", "technique.erosion"),
        ("裂线没有切开", "diagnostic.fracture"),
        ("分片断线", "technique.erosion"),
        ("灰度混合变黑", "diagnostic.binding"),
        ("粗糙度全黑", "diagnostic.binding"),
        ("分片没有高差", "diagnostic.fracture"),
        ("地上积水为什么变多了", "diagnostic.wet"),
        ("height blend mask", "diagnostic.mortar"),
        ("驱动分辨率", "technique.erosion"),
        ("最小值混合", "technique.relief"),
        ("旋转贴图", "technique.cells"),
        ("填料淹没表面", "diagnostic.mortar"),
        ("抛光遮罩", "diagnostic.polish"),
        ("凸处发亮", "technique.rough"),
        ("粒径级配", "technique.cells"),
        ("exposed aggregate", "technique.coating"),
        ("directional cracks", "diagnostic.fracture"),
        ("paint bridges cracks", "diagnostic.marking"),
        ("阴影穿透", "diagnostic.contact"),
        ("叶片叠压", "technique.registration"),
        ("坡度散布", "technique.reserve"),
        ("散布越界", "technique.reserve"),
        ("成簇散布", "technique.reserve"),
        ("草根位置限制", "technique.reserve"),
        ("叶片被截断", "technique.reserve"),
        ("root anchor", "technique.reserve"),
        ("leaf overhang", "technique.reserve"),
        ("变形后错位", "technique.registration"),
        ("切面发圆", "technique.cliff"),
        ("分层粗糙度", "technique.rough"),
        ("石块切面", "technique.cliff"),
        ("沿裂缝流下的雨水", "technique.wet"),
        ("刺绣织物", "material.needlework"),
        ("切面错台", "diagnostic.fracture"),
        ("发光舱板", "material.control_plate"),
        ("钉帽下陷", "technique.seat"),
        ("碎屑接触", "technique.obstacle"),
        ("焦化前沿", "technique.char"),
        ("浸没", "material.partial_immersion"),
        ("浸液", "technique.contact"),
    ],
)
def test_queries(query, expected):
    assert index().search(query)["results"][0]["id"] == expected


def test_surface_diagnostics_reach_height_and_partition_guides():
    kb = index()
    assert {"technique.relief", "technique.detail_normal"} <= kb.edges["diagnostic.grain"]
    assert {"technique.cells", "technique.erosion", "technique.relief"} <= kb.edges[
        "diagnostic.fracture"
    ]
    assert "technique.seam" in kb.edges["technique.cells"]
    for query, channel, expected in [
        ("单侧崩边", "mask", "technique.erosion"),
        ("浅凹痕", "height", "technique.relief"),
        ("人字拼", "mask", "technique.cells"),
    ]:
        hits = kb.search(query, kind="technique", channel=channel)["results"]
        assert hits[0]["id"] == expected


@pytest.mark.parametrize("source_id", [
    "island_splits", "banded_stock", "buried_fractures", "advancing_front",
])
def test_fracture_role_match_needs_review_only_when_bound(source_id):
    kb = index()
    assert "technique.fracture" in kb.edges[source_id] & kb.edges["through_cut"]
    assert {"diagnostic.opening", "technique.fracture"} <= kb.edges["diagnostic.fracture"]
    parts = [{"recipe_id": source_id, "alias": "field"}, {"recipe_id": "through_cut", "alias": "cut"}]
    link = {"cut.fracture": "field.fracture"}
    for auto, links in ((True, {}), (False, link)):
        recipe = compose_recipes(parts, links, auto)
        info = hints.composition({}, recipe, [])
        assert "field.fracture -> cut.fracture" in info["warnings"][0]
        assert info["knowledge"]["reasons"]["diagnostic.opening"] == "verify_fracture_source"
        for role in ("coverage", "height"):
            assert recipe["outputs"]["field.fracture"] in reachable(
                recipe["batch_dsl"], recipe["outputs"]["cut." + role]
            )
    separate = compose_recipes(parts, auto_wire=False)
    info = hints.composition({}, separate, ["field", "cut"])
    assert info["knowledge"]["ids"] == ["diagnostic.binding"]
    assert not info.get("warnings")


def test_scatter_and_grain_guides_are_reachable_from_their_consumers():
    kb = index()
    assert {"assembly.field", "assembly.roots", "meadow_strokes"} <= kb.parents[
        "technique.reserve"
    ]
    assert {"technique.coating", "technique.palette", "technique.rough"} <= kb.edges[
        "technique.grain"
    ]
    for term, kind, expected in [
        ("mineral specks", "technique", "technique.grain"),
        ("颗粒闪烁", "diagnostic", "diagnostic.grain"),
    ]:
        result = kb.search(term, kind=kind, channel="basecolor")
        assert result["results"][0]["id"] == expected


def test_local_finishes_replace_only_their_declared_inputs():
    polished = compose_recipes(["pooled_finish", "crest_polish"])
    assert polished["links"] == {"r2.height": "r1.height", "r2.roughness": "r1.roughness"}
    pins = polished["outputs"]
    graph = polished["batch_dsl"]
    assert pins["r1.height"] in reachable(graph, pins["r2.wear"])
    assert pins["r1.roughness"] not in reachable(graph, pins["r2.wear"])
    assert pins["r1.roughness"] in reachable(graph, pins["r2.roughness"])

    cut = compose_recipes(
        ["broken_contour", "banded_stock", "through_cut"], links={"r3.height": "r2.height"}
    )
    assert cut["links"] == {
        "r3.height": "r2.height",
        "r3.fracture": "r2.fracture",
        "r3.opacity": "r1.opacity",
    }
    pins = cut["outputs"]
    graph = cut["batch_dsl"]
    for channel in ("coverage", "height"):
        assert pins["r2.fracture"] in reachable(graph, pins["r3." + channel])
    assert pins["r1.opacity"] not in reachable(graph, pins["r3.height"])
    assert pins["r2.height"] not in reachable(graph, pins["r3.coverage"])


def test_exclusion_and_filter():
    assert index().search("无缝平铺")["results"][0]["id"] == "technique.seam"
    for q in ("釉面不要雨痕", "glazed tile without rain", "没有雨痕釉面"):
        found = index().search(q, limit=12)
        assert found["excluded"]
        assert found["results"][0]["id"] == "material.glazed"
        assert not any(
            "wet" in item["id"] or "rain" in item["id"] for item in found["results"]
        )
    assert (
        index().search(kind="recipe", channel="deposit", category="effects")["total"] == 1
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
    plain = kb.search("机械嵌板不要发光")
    assert "recessed_lattice" in {r["id"] for r in plain["results"]}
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
    assert set(kb.recipes) == {r["id"] for r in recipes}
    for r in recipes:
        row = kb.guides([r["id"]])["guides"][0]
        assert row["outputs"] == r["outputs"] and row["controls"]
        assert all(r["id"] in kb.parents[k] for k in row["links"])
    assert "material.painted_tile" in kb.ancestors(["broken_wash"])
    assert "material.needlework" in kb.ancestors(["technique.stitch"])


def test_independent_scan_missing_mask_link():
    data, recipes = source()
    row = next(r for r in recipes if r["id"] == "pressed_borders")
    row["links"].remove("technique.mask")
    with pytest.raises(ValueError, match="missing DSL links.*technique.mask"):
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
        ("specific.py", "slab.x_amount"),
        ("unrelated.py", "otherslab"),
    ]
    report = impact(snapshot, ids=["pooled_finish"], files=files)
    assert set(report["files_to_review"]) == {"specific.py"}
    assert "material.painted_tile" in report["dependencies"]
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
        next(r for r in recipes if r["id"] == "broken_wash")["outputs"].pop("ink")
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
        found = await call("sd_search_knowledge", query="刺绣织物")
        guide = (await call("sd_get_material_guide", ids=[found["results"][0]["id"]]))[
            "guides"
        ][0]
        planned = await call(
            guide["example_call"]["tool"], **guide["example_call"]["arguments"]
        )
        assert planned["id"] == "material.needlework"
        assert planned["dry_run"] and "build_args" not in planned
        for name, args in [
            ("sd_search_knowledge", {"limit": 13}),
            ("sd_get_material_guide", {"ids": ["unknown"]}),
            (
                "sd_plan_material",
                {"id": "material.glazed", "overrides": {"body": {"invented": 3}}},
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
    baseline = plan_material("material.painted_tile")
    nodes = {k: str(i) for i, k in enumerate(baseline["outputs"])}
    plan = plan_material(
        "material.painted_tile",
        output_nodes=nodes,
        normal_y="opengl",
        overrides={"body": {"mix_10.opacity_value": 0.10}},
    )
    assert plan["status"] == "ready_for_preflight" and not plan["unbound"]
    assert plan["build_args"]["nodes"][-1]["params"]["inversedy"]
    assert (
        sum(e["to"].startswith("existing:") for e in plan["build_args"]["connections"])
        == 5
    )
    assert plan_material("material.painted_tile") == baseline
    assert "build_args" not in plan_material("assembly.peel", detail="summary")
    unsupported = plan_material(
        "assembly.metal", required_channels=["anisotropylevel"]
    )
    assert unsupported["status"] == "unsupported" and "build_args" not in unsupported
    assert unsupported["knowledge"]["ids"] == ["diagnostic.anisotropy"]
    for kw in [
        {"color": [1]},
        {"strength": 2},
        {"color": [0, 0, float("nan")]},
        {"base": "broken_wash"},
        {"output_nodes": {"normal": "1", "height": "1"}},
        {"overrides": {"oops": {}}},
        {"overrides": {"body": {"mix_10.opacity_value": 100}}},
    ]:
        with pytest.raises((ValueError, BridgeRPCError)):
            plan_material("material.painted_tile", **kw)


def test_preflight_existing_outputs(tmp_path):
    targets = {
        channel: str(i)
        for i, channel in enumerate(plan_material("assembly.wash")["outputs"])
    }
    dsl = plan_material("assembly.wash", output_nodes=targets)["build_args"]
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


def test_local_normal_hint_after_resampling():
    import numpy as np

    from sd_mcp_server.vision.analyze import analyze_npy_array

    def audit(rgb):
        return hints.texture(analyze_npy_array(rgb, checks=["normal"]))

    pixels = np.full((16, 32, 3), (0.5, 0.5, 1.0), dtype=np.float32)
    pixels[7, :2] = [(0.1, 0.5, 0.8), (0.9, 0.5, 0.8)]
    assert "knowledge" not in audit(pixels)
    small = pixels.reshape(16, 16, 2, 3).mean(axis=2)
    report = audit(small)
    assert report["checks"]["normal"]["valid"]
    assert report["checks"]["normal"]["min_length"] == pytest.approx(0.6)
    assert report["knowledge"]["reasons"] == {
        "diagnostic.normal": "local_length_deviation"
    }
    xyz = small * 2 - 1
    fixed = xyz / np.linalg.norm(xyz, axis=-1, keepdims=True)
    assert "knowledge" not in audit((fixed + 1) * 0.5)
    skipped = {"valid": True, "skipped": True, "min_length": 0.1}
    assert "knowledge" not in hints.texture({"checks": {"normal": skipped}})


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
        ["pooled_finish", "broken_wash"]
    )
    assert "diagnostic.binding" in hints.composition({}, parts, ["r2"])["knowledge"]["ids"]
