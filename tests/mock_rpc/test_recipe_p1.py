import base64
from io import BytesIO

import pytest
from PIL import Image, ImageStat

from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from sd_mcp_server.protocol import BridgeRPCError
from sd_mcp_server.recipes import thumbnail, load_recipe_catalog
from sd_mcp_server.recipes.compose import compose_recipes
from tests.mock_rpc.test_mcp_server_e2e import _start_fake_plugin, _stop_fake_plugin, _parse_text_result

MAPS = "pbr_height_to_maps"
BRICK = "brick_wall_height"
DIRT = "surface_dirt_cavity_mask"


@pytest.mark.parametrize(
    "parts,links",
    [
        ([MAPS], {}),
        ([MAPS] * 9, {}),
        ([BRICK, {"recipe_id": MAPS, "alias": "r1"}], {}),
        ([BRICK, {"recipe_id": MAPS, "oops": 1}], {}),
        ([BRICK, MAPS, DIRT], {}),
        ([BRICK, MAPS], {"r2.height": "r1.normal"}),
        ([BRICK, MAPS], {"r2.invalid": "r1.height"}),
        ([DIRT, BRICK], {}),
        ([MAPS, MAPS], {"r1.height": "r2.height"}),
        ([BRICK, {"recipe_id": MAPS, "overrides": {"unknown": 0}}], {}),
    ],
)
def test_invalid_combinations(parts, links):
    with pytest.raises(BridgeRPCError):
        compose_recipes(parts, links)


def test_explicit_wiring_and_mask():
    result = compose_recipes([BRICK, MAPS, DIRT, "moss_patch_clusters"], {"r3.height": "r1.height"})
    assert result["links"] == {
        "r2.height": "r1.height",
        "r3.height": "r1.height",
        "r4.dirt_mask": "r3.dirt_mask",
    }
    assert result["outputs"]["r4.mask"] == "r4_gate_mask.unique_filter_output"
    assert {"from": result["outputs"]["r3.dirt_mask"], "to": "r4_gate_mask.source"} in result["batch_dsl"][
        "connections"
    ]
    assert not compose_recipes([BRICK, MAPS], auto_wire=False)["links"]
    assert compose_recipes([BRICK, DIRT], {"r2.height": "r1.height"}, False)["links"]
    assert compose_recipes(["metal_rust_patina_mask", MAPS])["links"]["r2.height"] == "r1.rust_height"


@pytest.mark.asyncio
async def test_compose_transaction(tmp_path, monkeypatch):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path / "state"))
    plugin = _start_fake_plugin(tmp_path / "state", tmp_path)
    try:
        target = {"instance_id": plugin["instance_id"]}
        created = _parse_text_result(
            await mcp.call_tool("sd_create_package", {**target, "graph_name": "composition"})
        )
        args = dict(
            **target,
            graph_id=created["graph_id"],
            expected_revision=created["revision"],
            recipes=[
                MAPS,
                {"recipe_id": MAPS, "alias": "paint", "overrides": {"normal_from_height.intensity": 4.5}},
            ],
        )

        async def call(**kwargs):
            return _parse_text_result(await mcp.call_tool("sd_compose_recipes", {**args, **kwargs}))

        graph = plugin["env"].ui_mgr.active_graph
        before = len(graph.getNodes())
        independent = await call(auto_wire=False)
        assert independent["planned_nodes_count"] == 10 and any("paint" in w for w in independent["warnings"])
        report = await call()
        assert report["valid"] and report["dry_run"], report
        assert report["links"] == {"paint.height": "r1.height"}
        assert report["planned_nodes_count"] == 9 and report["planned_connections_count"] == 8
        assert len(graph.getNodes()) == before
        original = graph.newNode

        def fail_late(definition):
            if len(graph.getNodes()) >= before + 7:
                raise RuntimeError("rollback during second recipe")
            return original(definition)

        with monkeypatch.context() as patch:
            patch.setattr(graph, "newNode", fail_late)
            assert (await call(dry_run=False, operation_id="failure"))["rolled_back"]
            assert len(graph.getNodes()) == before
        result = await call(dry_run=False, operation_id="commit")
        assert len(graph.getNodes()) == before + 9, result
        node_id = result["created_nodes"]["r2_normal_from_height"]
        assert result["outputs"]["paint.normal"] == f"existing:{node_id}.unique_filter_output"
        node = graph.getNodeFromId(node_id)
        assert (
            node.getPropertyValue(
                node.getPropertyFromId("intensity", plugin["env"].get_property_category().Input)
            ).get()
            == 4.5
        )
        assert (await call(dry_run=False, operation_id="stale"))["error_type"] == "STALE_TARGET"
        assert len(graph.getNodes()) == before + 9
    finally:
        client.close_all()
        _stop_fake_plugin(plugin)


@pytest.mark.asyncio
async def test_offline_thumbnails(tmp_path, monkeypatch):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path, toolsets={"inspect"}))
    try:
        monkeypatch.setattr(client, "call", lambda *a, **kw: pytest.fail("unexpected RPC"))
        assert "sd_compose_recipes" not in {t.name for t in await mcp.list_tools()}
        for recipe in load_recipe_catalog()["recipes"]:
            result = await mcp.call_tool("sd_get_recipe", {"recipe_id": recipe["id"], "thumbnail": True})
            data = _parse_text_result(result)
            assert "batch_dsl" not in data and data["thumbnail"]["port"] in recipe["outputs"]
            assert result.content[0].type == "image"
            with Image.open(BytesIO(base64.b64decode(result.content[0].data))) as image:
                assert image.size == (160, 160) and image.format == "PNG"
                assert ImageStat.Stat(image).stddev[0] > 1
        summary = _parse_text_result(
            await mcp.call_tool("sd_get_recipe", {"recipe_id": MAPS, "thumbnail": True, "detail": "summary"})
        )
        assert summary["thumbnail"]["sample_height"] == "hull_access_panels" and "height" in summary["inputs"]
        monkeypatch.setattr(thumbnail, "fingerprint", lambda _: "stale")
        for rid, error in [(MAPS, "PREVIEW_UNAVAILABLE"), ("../missing", "RECIPE_NOT_FOUND")]:
            res = await mcp.call_tool("sd_get_recipe", {"recipe_id": rid, "thumbnail": True})
            assert res.is_error and _parse_text_result(res)["error_type"] == error
        for tool, args in [("sd_list_recipes", {}), ("sd_get_recipe", {"recipe_id": MAPS})]:
            res = await mcp.call_tool(tool, args)
            assert not res.is_error and [c.type for c in res.content] == ["text"]
    finally:
        client.close_all()
