from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from sd_mcp_bridge.handlers import build_handler_registry
from sd_mcp_bridge.instances import InstanceRegistry
from sd_mcp_bridge.main_dispatcher import MainThreadDispatcher
from sd_mcp_bridge.operations import OperationStore
from sd_mcp_bridge.rpc_server import PluginRPCServer
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from tests.fakes import FakeSDEnv


def _start_fake_plugin(state_dir: Path, work_dir: Path) -> dict[str, Any]:
    env = FakeSDEnv(allowed_roots=[work_dir])
    registry = InstanceRegistry(state_dir=state_dir)
    instance_id = InstanceRegistry.generate_instance_id()
    auth_token = InstanceRegistry.generate_auth_token()
    handlers = build_handler_registry(instance_id=instance_id, env=env, state_dir=state_dir)
    dispatcher = MainThreadDispatcher(handlers, use_qt=False)
    op_store = OperationStore(instance_id=instance_id)
    server = PluginRPCServer(
        dispatcher=dispatcher,
        instance_id=instance_id,
        auth_token=auth_token,
        operation_store=op_store,
        registry=registry,
        host="127.0.0.1",
        port=0,
        designer_version=env.get_designer_version(),
        qt_binding=env.get_qt_binding(),
    )
    port = server.start()
    return {
        "env": env,
        "registry": registry,
        "instance_id": instance_id,
        "auth_token": auth_token,
        "dispatcher": dispatcher,
        "op_store": op_store,
        "server": server,
        "port": port,
    }


def _stop_fake_plugin(bundle: dict[str, Any]) -> None:
    bundle["server"].stop()
    bundle["dispatcher"].shutdown()


def _parse_text_result(call_res: Any) -> dict[str, Any]:
    # FastMCP call_tool returns (content_list, structured) or CallToolResult depending on version
    content = call_res.content if hasattr(call_res, "content") else call_res[0]
    text_blocks = [c for c in content if getattr(c, "type", None) == "text"]
    assert text_blocks, f"Expected text block in {content!r}"
    return json.loads(text_blocks[-1].text)


def _is_error_result(call_res: Any) -> bool:
    if hasattr(call_res, "is_error"):
        return bool(call_res.is_error)
    if hasattr(call_res, "isError"):
        return bool(call_res.isError)
    data = _parse_text_result(call_res)
    return data.get("ok") is False


@pytest.mark.asyncio
async def test_offline_then_online_full_phase1_workflow(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    config = ServerConfig(state_dir=state_dir, preview_size=128)
    mcp, client = create_server(config)

    try:
        # 1. Tool list contains all Phase 1 + Phase 2 core tools (no developer/execute_python!)
        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        expected_phase1 = {
            "sd_list_instances",
            "sd_get_status",
            "sd_get_operation_status",
            "sd_get_selection",
            "sd_list_packages",
            "sd_get_graph_summary",
            "sd_create_package",
            "sd_create_node",
            "sd_connect_nodes",
            "sd_disconnect_nodes",
            "sd_set_node_parameters",
            "sd_compute_graph",
            "sd_save_package",
            "sd_preview_node",
        }
        assert expected_phase1 <= tool_names
        assert len(tool_names) == 51
        assert {"sd_search_knowledge", "sd_get_material_guide", "sd_plan_material"} <= tool_names
        assert "sd_execute_python" not in tool_names

        # 2. Plugin offline -> sd_get_status distinguishes server_online vs plugin_connected
        offline_status = _parse_text_result(await mcp.call_tool("sd_get_status", {}))
        assert offline_status["server_online"] is True
        assert offline_status["plugin_connected"] is False

        # 3. Start plugin -> reconnect succeeds, tokens never leaked
        plugin = _start_fake_plugin(state_dir, work_dir)
        try:
            listed = _parse_text_result(await mcp.call_tool("sd_list_instances", {}))
            assert listed["reachable_count"] == 1
            assert plugin["auth_token"] not in json.dumps(listed)

            status = _parse_text_result(await mcp.call_tool("sd_get_status", {}))
            assert status["plugin_connected"] is True
            assert status["instance_id"] == plugin["instance_id"]
            assert status["capabilities"]["selection_query"] == "supported"
            assert status["capabilities"]["viewport_capture"] == "unverified"
            assert plugin["auth_token"] not in json.dumps(status)

            # 4. Create PBR package & graph
            created = _parse_text_result(
                await mcp.call_tool(
                    "sd_create_package",
                    {
                        "graph_name": "brick_wall",
                        "template": "pbr_metallic_roughness",
                        "operation_id": "op_create_1",
                    },
                )
            )
            gid = created["graph_id"]
            rev = created["revision"]
            assert len(created["output_nodes"]) == 6

            # Query operation status via sd_get_operation_status
            op_stat = _parse_text_result(
                await mcp.call_tool(
                    "sd_get_operation_status",
                    {"instance_id": plugin["instance_id"], "operation_id": "op_create_1"},
                )
            )
            assert op_stat["status"] == "succeeded"

            # 5. Create uniform node, connect to baseColor output, preview direct
            uni = _parse_text_result(
                await mcp.call_tool(
                    "sd_create_node",
                    {
                        "graph_id": gid,
                        "type_uri": "sbs::compositing::uniform",
                        "expected_revision": rev,
                        "position": [-288.0, 0.0],
                    },
                )
            )
            rev = uni["revision"]

            base_out_id = next(o["node_id"] for o in created["output_nodes"] if o["usage"] == "baseColor")
            conn = _parse_text_result(
                await mcp.call_tool(
                    "sd_connect_nodes",
                    {
                        "graph_id": gid,
                        "expected_revision": rev,
                        "connections": [
                            {
                                "from_node": uni["node_id"],
                                "from_pin": "unique_filter_output",
                                "to_node": base_out_id,
                                "to_pin": "inputNodeOutput",
                            }
                        ],
                    },
                )
            )
            rev = conn["revision"]

            # Verify selection tool returns actual selected nodes
            active_graph = plugin["env"].ui_mgr.active_graph
            plugin["env"].ui_mgr.selected_nodes = [active_graph.getNodeFromId(uni["node_id"])]
            sel = _parse_text_result(await mcp.call_tool("sd_get_selection", {"graph_id": gid}))
            assert sel["selected_node_ids"] == [uni["node_id"]]

            # Direct preview returns ImageContent + TextContent and cleans up temp file
            preview_res = await mcp.call_tool(
                "sd_preview_node",
                {"graph_id": gid, "node_id": uni["node_id"], "preview_size": 128},
            )
            blocks = preview_res.content if hasattr(preview_res, "content") else preview_res[0]
            assert any(
                getattr(b, "type", None) == "image"
                and getattr(b, "mime_type", getattr(b, "mimeType", None)) == "image/png"
                for b in blocks
            )
            prev_meta = _parse_text_result(preview_res)
            assert prev_meta["evaluation_mode"] == "direct_compute"
            assert prev_meta["returned_size"] == [128, 128]
            assert prev_meta["stats"]["precision"] == "approximate_display_png"
            # Confirm temp preview directory was cleaned up!
            tmp_inst_dir = state_dir / "tmp" / plugin["instance_id"]
            assert list(tmp_inst_dir.iterdir()) == []

            # 6. Dangling/isolated intermediate node triggers Tier-2 isolated copy fallback
            dangling = _parse_text_result(
                await mcp.call_tool(
                    "sd_create_node",
                    {
                        "graph_id": gid,
                        "type_uri": "sbs::compositing::uniform",
                        "expected_revision": rev,
                        "position": [-288.0, 288.0],
                    },
                )
            )
            rev = dangling["revision"]

            iso_preview_res = await mcp.call_tool(
                "sd_preview_node",
                {"graph_id": gid, "node_id": dangling["node_id"], "preview_size": 128},
            )
            iso_meta = _parse_text_result(iso_preview_res)
            assert iso_meta["evaluation_mode"] == "isolated_copy_probe_output"
            # Original graph revision must remain untouched by isolated preview!
            after_summary = _parse_text_result(await mcp.call_tool("sd_get_graph_summary", {"graph_id": gid}))
            assert after_summary["revision"] == rev

            # 7. Save package via save_as
            pkgs = _parse_text_result(await mcp.call_tool("sd_list_packages", {}))
            pkg_entry = pkgs["packages"][0]
            saved = _parse_text_result(
                await mcp.call_tool(
                    "sd_save_package",
                    {
                        "package_id": pkg_entry["package_id"],
                        "expected_revision": pkg_entry["revision"],
                        "mode": "save_as",
                        "file_path": str(work_dir / "brick_wall.sbs"),
                    },
                )
            )
            assert Path(saved["saved_path"]).exists()
        finally:
            _stop_fake_plugin(plugin)
    finally:
        client.close_all()


@pytest.mark.asyncio
async def test_multi_instance_requires_explicit_instance_id(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    p1 = _start_fake_plugin(state_dir, work_dir)
    p2 = _start_fake_plugin(state_dir, work_dir)
    config = ServerConfig(state_dir=state_dir)
    mcp, client = create_server(config)
    try:
        # Without instance_id -> INSTANCE_REQUIRED with both candidates
        res = await mcp.call_tool("sd_list_packages", {})
        assert _is_error_result(res)
        err_data = _parse_text_result(res)
        assert err_data["error_type"] == "INSTANCE_REQUIRED"
        assert len(err_data["candidates"]) == 2

        # With explicit instance_id -> succeeds
        ok = _parse_text_result(await mcp.call_tool("sd_list_packages", {"instance_id": p1["instance_id"]}))
        assert ok["instance_id"] == p1["instance_id"]
    finally:
        client.close_all()
        _stop_fake_plugin(p1)
        _stop_fake_plugin(p2)


@pytest.mark.asyncio
async def test_stdio_subprocess_clean_stdout_handshake(tmp_path: Path) -> None:
    """Bound each read, parse raw stdout strictly and drain the child pipes on exit."""
    import asyncio

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "sd_mcp_server.cli",
        "--transport",
        "stdio",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        limit=1024 * 1024,
        env={
            **os.environ,
            "SD_MCP_STATE_DIR": str(tmp_path / "empty_state"),
            "SD_MCP_TOOLSETS": "inspect,authoring,vision,publishing",
            "SD_MCP_LOG_LEVEL": "DEBUG",
        },
    )
    assert proc.stdin and proc.stdout and proc.stderr
    errors = asyncio.create_task(proc.stderr.read())

    async def send(method, params, request_id=None):
        envelope = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            envelope["id"] = request_id
        proc.stdin.write((json.dumps(envelope) + "\n").encode())
        await proc.stdin.drain()
        if request_id is not None:
            reply = json.loads(await asyncio.wait_for(proc.stdout.readline(), 15))
            assert reply["id"] == request_id
            return reply["result"]

    try:
        await send(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "0.1"},
            },
            1,
        )
        await send("notifications/initialized", {})
        tools = await send("tools/list", {}, 2)
        names = {t["name"] for t in tools["tools"]}
        assert {"sd_get_status", "sd_preview_node", "sd_build_graph_batch", "sd_analyze_texture", "sd_sat_batch_render", "sd_list_recipes"} <= names
        assert len(names) == 46 and "sd_apply_recipe" in names
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        stderr = await errors
    assert proc.returncode == 0, stderr.decode(errors="replace")
    assert not (await proc.stdout.read()).strip()


@pytest.mark.asyncio
async def test_stdio_roundtrip_against_live_bridge(tmp_path: Path) -> None:
    """Exercise the actual SDK wire format, including isError and structuredContent."""
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    state = tmp_path / "state"
    plugin = _start_fake_plugin(state, tmp_path)
    child = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sd_mcp_server.cli", "--state-dir", str(state), "--toolsets", "inspect,authoring"],
    )
    try:
        with anyio.fail_after(20):
            async with stdio_client(child) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    assert len(tools) == 32 and "sd_save_package" not in tools
                    for key in ("sd_search_knowledge", "sd_get_material_guide", "sd_plan_material"):
                        assert tools[key].annotations.read_only_hint
                    draft = await client.call_tool("sd_plan_material", {"id": "material.painted_tile", "detail":"full"})
                    assert draft.structured_content["build_args"]["dry_run"]
                    assert "sd_close_home_screen" in tools
                    made = await client.call_tool(
                        "sd_create_package", {"graph_name": "wire", "operation_id": "wire1"}
                    )
                    assert not made.is_error
                    data = made.structured_content
                    assert data == _parse_text_result(made)
                    assert data["instance_id"] == plugin["instance_id"]
                    query = await client.call_tool("sd_list_recipes", {"query":"木结","limit":1})
                    recipe_id = query.structured_content["recipes"][0]["id"]
                    assert recipe_id == "grain_deflection"
                    summary = await client.call_tool("sd_get_recipe", {"recipe_id":recipe_id,"detail":"summary"})
                    assert "batch_dsl" not in summary.structured_content
                    args = {"recipe_id":recipe_id,"graph_id":data["graph_id"],"expected_revision":data["revision"],
                            "overrides":{"eyes.random_mask": 0.4}}
                    plan = await client.call_tool("sd_apply_recipe", args)
                    assert plan.structured_content["dry_run"]
                    # The isolated server has no refreshed package catalog.
                    assert not plan.structured_content["valid"] and plan.structured_content["unverified_items"]
                    blocked = await client.call_tool(
                        "sd_apply_recipe", {**args, "dry_run": False, "operation_id": "unverified"}
                    )
                    assert blocked.is_error
                    committed = await client.call_tool("sd_build_graph_batch", {
                        "graph_id": data["graph_id"], "expected_revision": data["revision"],
                        "nodes": [{"ref": "n", "type": "sbs::compositing::uniform"}],
                        "connections": [], "dry_run": False, "operation_id": "wire-node",
                    })
                    assert committed.structured_content["created_nodes"]["n"]
                    assert committed.structured_content == _parse_text_result(committed)
                    failed = await client.call_tool(
                        "sd_create_node",
                        {
                            "type_uri": "sbs::compositing::uniform",
                            "expected_revision": "stale",
                            "graph_id": data["graph_id"],
                            "operation_id": "wire2",
                        },
                    )
                    assert failed.is_error
                    assert _parse_text_result(failed)["error_type"] == "STALE_TARGET"
                    status = await client.call_tool(
                        "sd_get_operation_status",
                        {
                            "instance_id": plugin["instance_id"],
                            "operation_id": "wire2",
                        },
                    )
                    assert status.structured_content["status"] == "failed"
    finally:
        _stop_fake_plugin(plugin)
