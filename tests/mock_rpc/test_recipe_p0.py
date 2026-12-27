import pytest

from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from sd_mcp_server.recipes.library import get_recipe, prepare_recipe, recipe_page, load_recipe_catalog
from sd_mcp_server.protocol import BridgeRPCError
from tests.mock_rpc.test_mcp_server_e2e import _start_fake_plugin, _stop_fake_plugin, _parse_text_result


@pytest.fixture
def server(tmp_path):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path / "state"))
    try:
        yield mcp, client
    finally:
        client.close_all()


@pytest.mark.asyncio
async def test_paged_search_and_views(server):
    mcp, _ = server
    page = _parse_text_result(await mcp.call_tool("sd_list_recipes", {}))
    ids = []
    assert page["count"] == 5
    assert "description" not in page["recipes"][0]
    while True:
        ids.extend(r["id"] for r in page["recipes"])
        if page["next_offset"] is None:
            break
        page = _parse_text_result(
            await mcp.call_tool("sd_list_recipes", {"offset": page["next_offset"], "limit": 6})
        )
    assert len(ids) == len(set(ids)) == page["total"]
    assert recipe_page(offset=page["total"])["next_offset"] is None
    assert recipe_page(query="unknown-xyz")["count"] == 0
    assert recipe_page(query="LOW poly")["recipes"][0]["id"] == "facet_crystal_planes"
    assert recipe_page(query="风格化 发光")["recipes"][0]["id"] == "lava_emissive_fissures"
    assert recipe_page(query="wood", limit=1)["recipes"][0]["category"] == "wood"
    assert recipe_page(query="paper_handmade_pulp")["recipes"][0]["id"] == "paper_handmade_pulp"
    for args in [{"offset": -1}, {"limit": 0}, {"limit": 21}]:
        result = await mcp.call_tool("sd_list_recipes", args)
        assert result.is_error
    for detail, cap in [("compact", 20), ("summary", 5), ("full", 2)]:
        page = _parse_text_result(await mcp.call_tool("sd_list_recipes", {"detail": detail, "limit": 20}))
        assert page["count"] == page["next_offset"] == cap
        item = _parse_text_result(
            await mcp.call_tool("sd_get_recipe", {"recipe_id": ids[0], "detail": detail})
        )
        assert item == page["recipes"][0]
        assert ("batch_dsl" in item) == (detail == "full")
        assert ("controls" in item) == (detail == "summary")
    assert "batch_dsl" in _parse_text_result(await mcp.call_tool("sd_get_recipe", {"recipe_id": ids[0]}))


@pytest.mark.parametrize(
    "overrides",
    [
        {"brick_tiles.x_amount": True},
        {"brick_tiles.x_amount": 2.5},
        {"brick_tiles.x_amount": 99},
        {"brick_tiles.type": 1},
        {"brick_tiles.$outputsize": 16},
        {"chip_slope.Intensity": float("nan")},
        {"chip_slope.Intensity": "0.3"},
        {"chip_slope.Intensity": [0.2]},
    ],
)
def test_override_validation(overrides):
    with pytest.raises(BridgeRPCError):
        prepare_recipe("brick_wall_height", overrides)


@pytest.mark.asyncio
async def test_recipe_preflight_and_commit(server, tmp_path):
    mcp, client = server
    plugin = _start_fake_plugin(tmp_path / "state", tmp_path)
    try:
        target = {"instance_id": plugin["instance_id"]}
        created = _parse_text_result(
            await mcp.call_tool("sd_create_package", {**target, "graph_name": "test_recipe"})
        )
        params = dict(
            **target,
            recipe_id="pbr_height_to_maps",
            graph_id=created["graph_id"],
            expected_revision=created["revision"],
            overrides={"normal_from_height.intensity": 4.5, "normal_from_height.inversedy": True},
        )

        async def apply(**extra):
            return await mcp.call_tool("sd_apply_recipe", {**params, **extra})

        graph = plugin["env"].ui_mgr.active_graph
        before = len(graph.getNodes())
        plan = _parse_text_result(await apply())
        assert plan["dry_run"] and plan["valid"] and plan["planned_nodes_count"] == 5
        assert (await apply(recipe_id="missing")).is_error
        assert (await apply(dry_run=False, overrides={"unknown": 2})).is_error
        assert (await apply(dry_run=False, recipe_id="brick_wall_height", overrides={})).is_error
        assert len(graph.getNodes()) == before
        original_new_node = graph.newNode

        def fail_normal(definition):
            if definition == "sbs::compositing::normal":
                raise RuntimeError("test rollback after two nodes")
            return original_new_node(definition)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(graph, "newNode", fail_normal)
            failed = await apply(dry_run=False, operation_id="fail_once")
            assert failed.is_error
            assert _parse_text_result(failed)["rolled_back"]
            assert len(graph.getNodes()) == before

        result = await apply(dry_run=False, operation_id="create_once")
        data = _parse_text_result(result)
        assert not result.is_error, data
        assert data["revision"] != created["revision"]
        assert len(graph.getNodes()) == before + 5
        node_id = data["created_nodes"]["normal_from_height"]
        assert data["outputs"]["normal"] == f"existing:{node_id}.unique_filter_output"
        node = graph.getNodeFromId(node_id)
        prop = node.getPropertyFromId("intensity", plugin["env"].get_property_category().Input)
        assert node.getPropertyValue(prop).get() == 4.5
        flip = node.getPropertyFromId("inversedy", plugin["env"].get_property_category().Input)
        assert node.getPropertyValue(flip).get() is True
        assert get_recipe("pbr_height_to_maps")["batch_dsl"]["nodes"][2]["params"]["intensity"] == 2.0
        stale = await apply(dry_run=False, operation_id="stale")
        assert _parse_text_result(stale)["error_type"] == "STALE_TARGET"
        assert len(graph.getNodes()) == before + 5
        status = await mcp.call_tool("sd_get_operation_status", {**target, "operation_id": "create_once"})
        assert _parse_text_result(status)["status"] == "succeeded"
    finally:
        client.close_all()
        _stop_fake_plugin(plugin)


@pytest.mark.asyncio
async def test_inspect_cannot_apply(tmp_path):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path, toolsets={"inspect"}))
    try:
        tools = {t.name for t in await mcp.list_tools()}
        assert "sd_apply_recipe" not in tools
        assert {"sd_list_recipes", "sd_get_recipe"} <= tools
    finally:
        client.close_all()


def test_all_recipe_controls_match_declared_nodes():
    for recipe in load_recipe_catalog()["recipes"]:
        summary = recipe_page(query=recipe["id"], detail="summary")["recipes"][0]
        assert summary["id"] == recipe["id"]
        controls = summary["controls"]
        assert len(controls) == len(recipe["tunable_parameters"])
        for bound in (0, 1):
            overrides = {name: spec["range"][bound] for name, spec in controls.items()}
            prepared = prepare_recipe(recipe["id"], overrides)
            expected = get_recipe(recipe["id"])
            for node in expected["batch_dsl"]["nodes"]:
                for key in node["params"]:
                    name = node["ref"] + "." + key
                    if name in overrides:
                        assert controls[name]["default"] == node["params"][key]
                        node["params"][key] = [overrides[name]] * 2 if name == "weave_gen.gap" else overrides[name]
            for name, spec in controls.items():
                for ref in spec.get("linked_refs", ()):
                    peer = next(n for n in expected["batch_dsl"]["nodes"] if n["ref"] == ref)
                    peer["params"][name.split(".", 1)[1]] = overrides[name]
            assert prepared == expected
            assert get_recipe(recipe["id"])["batch_dsl"] == recipe["batch_dsl"]


@pytest.mark.asyncio
async def test_bad_overrides_do_not_touch_bridge(server, monkeypatch):
    mcp, client = server
    monkeypatch.setattr(client, "call", lambda *a, **kw: pytest.fail("unexpected RPC"))
    for fields in (
        {"recipe_id": "absent"},
        {"overrides": {"brick_tiles.x_amount": 1.1}},
        {"graph_id": " "},
        {"expected_revision": ""},
    ):
        payload = {
            "recipe_id": "brick_wall_height",
            "graph_id": "g",
            "expected_revision": "rev",
            "dry_run": False,
            **fields,
        }
        result = await mcp.call_tool("sd_apply_recipe", payload)
        assert result.is_error

def test_normal_control_boolean_and_legacy_conversion(tmp_path):
    from sd_mcp_server.catalog import NodeCatalog
    from sd_mcp_server.dsl import compile_batch_plan

    catalog = NodeCatalog(tmp_path)
    uri = "sbs::compositing::normal"
    inputs = {p["id"]: p for p in catalog.get_entry(uri)["inputs"]}
    assert "normalformat" not in inputs
    assert inputs["inversedy"]["type"] == "bool" and inputs["inversedy"]["default"] is False

    def plan(params):
        return compile_batch_plan(nodes=[dict(ref="n", type=uri, params=params)],
                                  connections=[], graph_summary={}, catalog=catalog)

    for value in (False, True):
        legacy = {"normalformat": int(value)}
        assert plan(legacy)["compiled_payload"]["nodes"][0]["params"]["inversedy"] is value
        assert "inversedy" not in legacy
        recipe = prepare_recipe("pbr_height_to_maps", {"normal_from_height.normalformat": int(value)})
        assert recipe["batch_dsl"]["nodes"][2]["params"]["inversedy"] is value
    for params in ({"inversedy":1}, {"normalformat":2}, {"inversedy":False,"normalformat":1}):
        assert not plan(params)["valid"]
        with pytest.raises(BridgeRPCError):
            prepare_recipe("pbr_height_to_maps", {"normal_from_height."+k:v for k,v in params.items()})
