import base64
from io import BytesIO

import pytest
from PIL import Image, ImageStat

from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from sd_mcp_server.protocol import BridgeRPCError
from sd_mcp_server.recipes import thumbnail, load_recipe_catalog
from sd_mcp_server.recipes.compose import _bind, compose_recipes
from tests.mock_rpc.test_mcp_server_e2e import _start_fake_plugin, _stop_fake_plugin, _parse_text_result

TRAILS = "source_trails"
CAPS = "seated_caps"
BORDER = "pressed_borders"


def test_replacing_sample_drops_only_private_ancestors():
    dsl = {
        "nodes": [{"ref": name} for name in ("shared", "kept", "private", "seed", "body")],
        "connections": [
            {"from": "shared.out", "to": "private.a"},
            {"from": "shared.out", "to": "body.b"},
            {"from": "kept.out", "to": "private.b"},
            {"from": "private.out", "to": "seed.a"},
            {"from": "seed.out", "to": "body.a"},
        ],
    }
    recipe = {"batch_dsl": dsl, "outputs": {"value": "body.out", "aux": "kept.out"}}
    port = {"pin": "body.a", "replace": "seed"}
    with pytest.raises(BridgeRPCError):
        _bind(recipe, port, {"private.scale": 2})
    assert _bind(recipe, port, {}) == "body.a"
    assert [n["ref"] for n in dsl["nodes"]] == ["shared", "kept", "body"]
    assert dsl["connections"] == [{"from": "shared.out", "to": "body.b"}]


@pytest.mark.parametrize(
    "parts,links",
    [
        ([TRAILS], {}),
        ([TRAILS] * 9, {}),
        ([CAPS, {"recipe_id": TRAILS, "alias": "r1"}], {}),
        ([CAPS, {"recipe_id": TRAILS, "oops": 1}], {}),
        ([CAPS, BORDER, TRAILS], {}),
        ([CAPS, TRAILS], {"r2.mask": "r1.height"}),
        ([CAPS, TRAILS], {"r2.invalid": "r1.mask"}),
        ([TRAILS, CAPS], {"r1.mask": "r2.mask"}),
        ([TRAILS, TRAILS], {"r2.mask": "r1.deposit"}),
        ([CAPS, {"recipe_id": TRAILS, "overrides": {"unknown": 0}}], {}),
    ],
)
def test_invalid_combinations(parts, links):
    with pytest.raises(BridgeRPCError):
        compose_recipes(parts, links)


def test_explicit_wiring_and_mask():
    result = compose_recipes([CAPS, BORDER, TRAILS], {"r3.mask": "r1.mask"})
    assert result["links"] == {"r3.mask": "r1.mask"}
    assert {"from": result["outputs"]["r1.mask"], "to": "r3_range_1.input1"} in result["batch_dsl"]["connections"]
    assert not compose_recipes([CAPS, TRAILS], auto_wire=False)["links"]
    assert compose_recipes([CAPS, TRAILS], {"r2.mask": "r1.mask"}, False)["links"]
    assert compose_recipes(["pooled_finish", "island_splits"])["links"] == {"r2.unit_mask": "r1.tile_mask"}


@pytest.mark.asyncio
async def test_compose_transaction(tmp_path, monkeypatch, atomic_probe):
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
                atomic_probe,
                {"recipe_id": atomic_probe, "alias": "paint", "overrides": {"probe.intensity": 4.5}},
            ],
        )

        async def call(**kwargs):
            return _parse_text_result(await mcp.call_tool("sd_compose_recipes", {**args, **kwargs}))

        graph = plugin["env"].ui_mgr.active_graph
        before = len(graph.getNodes())
        independent = await call(auto_wire=False)
        assert independent["planned_nodes_count"] == 6 and any("paint" in w for w in independent["warnings"])
        report = await call()
        assert report["valid"] and report["dry_run"], report
        assert report["links"] == {"paint.height": "r1.height"}
        assert report["planned_nodes_count"] == 5 and report["planned_connections_count"] == 4
        assert len(graph.getNodes()) == before
        original = graph.newNode

        def fail_late(definition):
            if len(graph.getNodes()) >= before + 4:
                raise RuntimeError("rollback during second recipe")
            return original(definition)

        with monkeypatch.context() as patch:
            patch.setattr(graph, "newNode", fail_late)
            assert (await call(dry_run=False, operation_id="failure"))["rolled_back"]
            assert len(graph.getNodes()) == before
        result = await call(dry_run=False, operation_id="commit")
        assert len(graph.getNodes()) == before + 5, result
        node_id = result["created_nodes"]["r2_probe"]
        assert result["outputs"]["paint.normal"] == f"existing:{node_id}.unique_filter_output"
        node = graph.getNodeFromId(node_id)
        assert (
            node.getPropertyValue(
                node.getPropertyFromId("intensity", plugin["env"].get_property_category().Input)
            ).get()
            == 4.5
        )
        assert (await call(dry_run=False, operation_id="stale"))["error_type"] == "STALE_TARGET"
        assert len(graph.getNodes()) == before + 5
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
            await mcp.call_tool("sd_get_recipe", {"recipe_id": TRAILS, "thumbnail": True, "detail": "summary"})
        )
        assert summary["thumbnail"]["sample_height"] is None and "mask" in summary["inputs"]
        monkeypatch.setattr(thumbnail, "fingerprint", lambda _: "stale")
        for rid, error in [(TRAILS, "PREVIEW_UNAVAILABLE"), ("../missing", "RECIPE_NOT_FOUND")]:
            res = await mcp.call_tool("sd_get_recipe", {"recipe_id": rid, "thumbnail": True})
            assert res.is_error and _parse_text_result(res)["error_type"] == error
        for tool, args in [("sd_list_recipes", {}), ("sd_get_recipe", {"recipe_id": TRAILS})]:
            res = await mcp.call_tool(tool, args)
            assert not res.is_error and [c.type for c in res.content] == ["text"]
    finally:
        client.close_all()
