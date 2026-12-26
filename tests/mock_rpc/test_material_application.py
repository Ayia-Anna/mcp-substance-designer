"""Compare compact material calls with a full batch at the RPC boundary."""

import json
import os
from pathlib import Path

import pytest
from sd_mcp_server import ServerConfig, server
from sd_mcp_server.catalog import NodeCatalog
from sd_mcp_server.cli import build_parser


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "toolsets", ["inspect", "inspect,authoring,vision,publishing,advanced"]
)
async def test_material_profile_intersects_enabled_toolsets(tmp_path, toolsets):
    args = build_parser().parse_args(
        [
            "--state-dir",
            str(tmp_path),
            "--tool-profile",
            "material",
            "--enable-developer-tools",
            "--toolsets",
            toolsets,
        ]
    )
    mcp, client = server.create_server(ServerConfig.from_env(**vars(args)))
    try:
        tools = {t.name for t in await mcp.list_tools()}
        assert "sd_execute_python" not in tools
        assert "sd_plan_material" in tools and "sd_get_operation_status" in tools
        if toolsets == "inspect":
            assert len(tools) == 9 and "sd_apply_recipe" not in tools
        else:
            assert tools == server.MATERIAL_TOOLS and len(tools) == 18
        assert [p.name for p in await mcp.list_prompts()] == ["plan_material_preset"]
        plan = await mcp.call_tool("sd_plan_material", {"id": "material.plaster"})
        assert (
            not plan.is_error
            and plan.structured_content["apply_args"]["recipe_id"] == "material.plaster"
        )
    finally:
        client.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("recipe_id", ["material.wet_plaster", "assembly.wet"])
async def test_apply_material(tmp_path, monkeypatch, recipe_id):
    catalog = NodeCatalog(tmp_path / "catalog")
    packages = os.environ.get("SD_MCP_TEST_PACKAGES")
    if packages:
        catalog.refresh({"builtin": Path(packages)}, designer_version="15.1.3")
    monkeypatch.setattr(server, "NodeCatalog", lambda state: catalog)
    mcp, client = server.create_server(ServerConfig(state_dir=tmp_path))
    outputs = [
        {"usage": key, "node_id": str(i)}
        for i, key in enumerate(
            [
                "baseColor",
                "roughness",
                "normal",
                "metallic",
                "height",
                "ambientOcclusion",
            ]
        )
    ]
    graph = {"graph_id": "g", "expected_revision": "r"}
    summary = {
        "graph_id": "g",
        "revision": "r",
        "connections": [],
        "nodes": [
            {"node_id": output["node_id"], "definition_id": "sbs::compositing::output"}
            for output in outputs
        ],
    }
    commits = []

    def rpc(method, params, **kwargs):
        if method == "workspace.get_graph_summary":
            return summary
        if method == "graph.get_node_bboxes":
            return {"bboxes": {}}
        assert method == "graph.build_batch"
        commits.append(params)
        return {
            "created_nodes": {n["ref"]: f"n{i}" for i, n in enumerate(params["nodes"])}
        }

    monkeypatch.setattr(client, "call", rpc)

    async def run(tool, args, error=None):
        result = await mcp.call_tool(tool, args)
        assert result.is_error == (error is not None), result.content[0].text
        data = json.loads(result.content[0].text)
        if error:
            assert data["error_type"] == error
        return data

    try:
        options = {
            "id": recipe_id,
            "output_nodes": outputs,
            "normal_y": "opengl",
            "base": "plaster_stucco_wall_height",
            "strength": 0.75,
            "color": [0.4, 0.32, 0.26],
            "color_space": "linear",
            "overrides": {"body": {"plaster_grit_mix.opacity_value": 0.10}},
        }
        short = await run("sd_plan_material", options)
        assert short["next_tool"] == "sd_apply_recipe" and "build_args" not in short
        args = {**short["apply_args"], **graph}
        args.pop("dry_run")
        check = await run("sd_apply_recipe", args)
        assert check["dry_run"] and not check["plan"]["unbound"]
        assert len(check["outputs"]) == 6 and not commits
        await run(
            "sd_apply_recipe",
            {**args, "expected_revision": "old", "dry_run": False},
            "STALE_TARGET",
        )
        await run(
            "sd_apply_recipe",
            {**args, "required_channels": ["sss"], "dry_run": False},
            "UNSUPPORTED_CAPABILITY",
        )
        assert not commits
        if not packages:
            assert not check["valid"] and check["unverified_items"]
            await run(
                "sd_apply_recipe", {**args, "dry_run": False}, "BATCH_VALIDATION_FAILED"
            )
            assert not commits
            return
        assert check["valid"], check["conflicts"]
        full = await run("sd_plan_material", {**options, "detail": "full"})
        applied = await run(
            "sd_apply_recipe", {**args, "operation_id": "short", "dry_run": False}
        )
        assert not applied["dry_run"] and all(
            s.startswith("existing:") for s in applied["outputs"].values()
        )
        await run(
            "sd_build_graph_batch",
            {**graph, **full["build_args"], "operation_id": "long", "dry_run": False},
        )
        assert len(commits) == 2
        for payload in commits:
            payload.pop("operation_id")
        assert commits[0] == commits[1]
    finally:
        client.close_all()
