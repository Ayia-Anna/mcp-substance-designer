"""Guard native property names on the write path, independently of the SAT exporter."""

import os

import pytest
from sd_mcp_server import ServerConfig, create_server
from sd_mcp_server.catalog import NodeCatalog
from sd_mcp_server.catalog.atomic_nodes import ATOMIC_NODES, PREFIX, atomic_params
from sd_mcp_server.dsl import compile_batch_plan
from sd_mcp_server.protocol import BridgeRPCError, ErrorCode
from sd_mcp_server.recipes.library import load_recipe_catalog, prepare_recipe


def test_typed_parameter_translation():
    assert atomic_params(
        PREFIX + "levels", {"leveloutlow": 0.3, "levelinmid": 0.7}
    ) == {"leveloutlow": [0.3, 0.3, 0.3, 0.0], "levelinmid": [0.7, 0.7, 0.7, 0.5]}
    assert atomic_params(PREFIX + "emboss", {"angle": 0.1}) == {"lightangle": 0.1}
    assert atomic_params(PREFIX + "hsl", {"lightness": 0.4}) == {"luminosity": 0.4}
    assert atomic_params("library://builtin/user.sbs#blur", {"angle": 0.1}) == {
        "angle": 0.1
    }
    with pytest.raises(ValueError):
        atomic_params(PREFIX + "blend", {"opacity_value": 0.4, "opacitymult": 0.6})
    with pytest.raises(ValueError):
        atomic_params(PREFIX + "levels", {"levelinhigh": [1, 1]})
    brush = "brushed_metal_anisotropy"
    assert prepare_recipe(brush, {"brush_blur.angle": 0.2}) == prepare_recipe(
        brush, {"brush_blur.mblurangle": 0.2}
    )
    with pytest.raises(BridgeRPCError):
        prepare_recipe(brush, {"brush_blur.angle": 0.2, "brush_blur.mblurangle": 0.2})


def test_compiled_write_payload_and_conflict_checks(tmp_path):
    catalog = NodeCatalog(tmp_path)
    nodes = [
        {"ref": "a", "type": PREFIX + "directionalblur", "params": {"angle": 0.35}},
        {"ref": "b", "type": PREFIX + "blend", "params": {"opacity_value": 0.45}},
        {"ref": "c", "type": PREFIX + "directionalwarp"},
        {"ref": "d", "type": PREFIX + "warp"},
        {"ref": "e", "type": PREFIX + "pixelprocessor"},
        {"ref": "f", "type": PREFIX + "levels", "params": {"leveloutlow": 0.1}},
    ]
    connections = [
        {"from": "a", "to": "b.source"},
        {"from": "b", "to": "c.input"},
        {"from": "a", "to": "c.intensityinput"},
        {"from": "c", "to": "d.input"},
        {"from": "d", "to": "e.input0"},
        {"from": "e", "to": "f.input1"},
        {"from": "f", "to": "existing:99.input"},
    ]
    summary = {
        "nodes": [{"node_id": "99", "definition_id": PREFIX + "warp"}],
        "connections": [],
    }

    def compile_graph():
        return compile_batch_plan(
            nodes=nodes, connections=connections, catalog=catalog, graph_summary=summary
        )

    plan = compile_graph()
    assert plan["valid"], plan
    payload = plan["compiled_payload"]
    assert payload["nodes"][0]["type"] == PREFIX + "dirmotionblur"
    assert payload["nodes"][0]["params"] == {"mblurangle": 0.35}
    assert payload["nodes"][1]["params"] == {"opacitymult": 0.45}
    assert payload["nodes"][-1]["params"]["leveloutlow"] == [0.1, 0.1, 0.1, 0.0]
    assert [c["to_pin"] for c in payload["connections"]] == [
        "source",
        "input1",
        "inputintensity",
        "input1",
        "input",
        "input1",
        "input1",
    ]
    summary["connections"] = [
        {"from_node": "prior", "from_pin": "out", "to_node": "99", "to_pin": "input1"}
    ]
    assert not compile_graph()["valid"]


@pytest.mark.asyncio
async def test_direct_edits_scope_aliases_by_target_definition(tmp_path, monkeypatch):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path))
    calls = []

    def rpc(method, payload, **kw):
        calls.append(method)
        if method == "workspace.get_graph_summary":
            return {
                "nodes": [
                    {"node_id": "a", "definition_id": PREFIX + "dirmotionblur"},
                    {
                        "node_id": "b",
                        "definition_id": "library://builtin/test.sbs#other",
                    },
                    {"node_id": "w", "definition_id": PREFIX + "directionalwarp"},
                ]
            }
        return payload

    monkeypatch.setattr(client, "call", rpc)

    async def call(name, **args):
        result = await mcp.call_tool(
            name, dict(graph_id="g", expected_revision="v1", **args)
        )
        assert not result.is_error, result
        return result.structured_content

    made = await call(
        "sd_create_node", type_uri=PREFIX + "directionalblur", params={"angle": 0.1}
    )
    assert made["type_uri"] == PREFIX + "dirmotionblur" and made["params"] == {
        "mblurangle": 0.1
    }
    changed = await call(
        "sd_set_node_parameters",
        updates=[{"node_id": k, "params": {"angle": 0.2}} for k in ("a", "b")],
    )
    assert changed["updates"][0]["params"] == {"mblurangle": 0.2}
    assert changed["updates"][1]["params"] == {"angle": 0.2}
    assert calls.count("workspace.get_graph_summary") == 1
    edge = {
        "from_node": "b",
        "to_node": "w",
        "from_pin": "output",
        "to_pin": "intensityinput",
    }
    for tool in ("sd_connect_nodes", "sd_disconnect_nodes"):
        res = await call(tool, connections=[edge])
        assert res["connections"][0]["to_pin"] == "inputintensity"
    exposed = await call(
        "sd_expose_parameter",
        node_id="a",
        param_id="angle",
        expose_id="a",
        label="Angle",
    )
    assert exposed["param_id"] == "mblurangle"
    edited = await call(
        "sd_edit_function_graph",
        node_id="a",
        param_id="angle",
        expression_ast={"op": "const", "value": 0.3},
    )
    assert edited["param_id"] == "mblurangle"


@pytest.mark.asyncio
async def test_schema_source_selection(tmp_path, monkeypatch):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path))
    uri = PREFIX + "blend"

    def offline(*args, **kw):
        raise BridgeRPCError(ErrorCode.MAIN_THREAD_TIMEOUT, "PLUGIN_OFFLINE", "offline")

    monkeypatch.setattr(client, "call", offline)

    async def get(**kw):
        return await mcp.call_tool("sd_inspect_node_schema", {"type_uri": uri, **kw})

    assert (await get()).structured_content["source"] == "local_catalog"
    assert (await get(source="live")).is_error
    monkeypatch.setattr(
        client,
        "call",
        lambda *a, **kw: {
            "source": "live_plugin_introspection",
            "inputs": [{"id": "source"}],
        },
    )
    assert (await get()).structured_content["inputs"][0]["channel"] == "any"
    assert (await get(source="local")).structured_content["source"] == "local_catalog"


@pytest.mark.skipif(
    not os.getenv("SD_MCP_TEST_SCHEMA_INSTANCE"),
    reason="Explicit live schema instance required",
)
@pytest.mark.asyncio
async def test_catalog_and_recipe_contracts_on_designer():
    # Native schema probes only, in transient packages. Never submit a graph or access the active document.
    mcp, client = create_server()
    schemas = {}
    try:
        for entry in ATOMIC_NODES:
            uri = entry["type_uri"]
            result = await mcp.call_tool(
                "sd_inspect_node_schema",
                {
                    "type_uri": uri,
                    "source": "live",
                    "instance_id": os.environ["SD_MCP_TEST_SCHEMA_INSTANCE"],
                },
            )
            assert not result.is_error, result.content[0].text
            native = result.structured_content
            assert (
                native["source"] == "live_plugin_introspection"
                and native["type_uri"] == uri
            )
            schemas[uri] = native
            for direction in ("inputs", "outputs"):
                pins = {p["id"]: p for p in native[direction]}
                for pin in entry[direction]:
                    assert pin["id"] in pins, (uri, pin)
                    if direction == "inputs":
                        actual = pins[pin["id"]]
                        assert actual["connectable"] == pin["connectable"], (uri, pin)
                        if not pin["connectable"]:
                            assert actual["default"] == pin["default"], (
                                uri,
                                pin,
                                actual,
                            )
    finally:
        client.close_all()
    from sd_mcp_server.knowledge.index import index
    from sd_mcp_server.knowledge.plan import plan_material

    cases = load_recipe_catalog()["recipes"]
    for key, item in index().rows.items():
        if item["kind"] in ("material", "assembly"):
            plan = plan_material(key, required_channels=["ao"])
            cases.append({"batch_dsl": plan["build_args"]})
    for recipe in cases:
        dsl = recipe["batch_dsl"]
        nodes = {n["ref"]: n["type"] for n in dsl["nodes"]}
        for n in dsl["nodes"]:
            if n["type"].startswith(PREFIX):
                params = {
                    p["id"]: p
                    for p in schemas[n["type"]]["inputs"]
                    if not p["connectable"]
                }
                assert n["params"].keys() <= params.keys(), n
                for k, v in atomic_params(n["type"], n["params"]).items():
                    if params[k]["type"] == "float4":
                        assert len(v) == 4
        for edge in dsl["connections"]:
            for name, direction in (("from", "outputs"), ("to", "inputs")):
                ref, pin = edge[name].split(".")
                if nodes[ref].startswith(PREFIX):
                    assert pin in {p["id"] for p in schemas[nodes[ref]][direction]}, (
                        edge
                    )
