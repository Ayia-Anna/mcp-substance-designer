from __future__ import annotations

import json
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

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _parse_text(res: Any) -> dict[str, Any]:
    content = res.content if hasattr(res, "content") else res[0]
    texts = [c for c in content if getattr(c, "type", None) == "text"]
    assert texts
    return json.loads(texts[-1].text)


def _start_plugin(state_dir: Path, work_dir: Path, resources_dir: Path) -> dict[str, Any]:
    env = FakeSDEnv(allowed_roots=[work_dir], resources_dir=resources_dir)
    registry = InstanceRegistry(state_dir=state_dir)
    iid = InstanceRegistry.generate_instance_id()
    tok = InstanceRegistry.generate_auth_token()
    handlers = build_handler_registry(instance_id=iid, env=env, state_dir=state_dir)
    dispatcher = MainThreadDispatcher(handlers, use_qt=False)
    op_store = OperationStore(instance_id=iid)
    srv = PluginRPCServer(
        dispatcher=dispatcher,
        instance_id=iid,
        auth_token=tok,
        operation_store=op_store,
        registry=registry,
        host="127.0.0.1",
        port=0,
        designer_version=env.get_designer_version(),
        qt_binding=env.get_qt_binding(),
    )
    srv.start()
    return {"env": env, "instance_id": iid, "dispatcher": dispatcher, "server": srv}


@pytest.mark.asyncio
async def test_phase2_full_productivity_workflow(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    res_dir = tmp_path / "designer_res"
    pkg_dir = res_dir / "packages"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "pattern_tile_generator.sbs").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <package><content><graph>
          <identifier v="tile_generator"/>
          <attributes><category v="Generators/Patterns"/><label v="Tile generator grayscale"/></attributes>
          <paraminputs><paraminput><identifier v="x_amount"/><type v="16"/><defaultValue><constantValueInt1 v="10"/></defaultValue></paraminput></paraminputs>
          <graphOutputs><graphoutput><identifier v="output"/><channels v="2"/></graphoutput></graphOutputs>
        </graph></content></package>""",
        encoding="utf-8",
    )

    plugin = _start_plugin(state_dir, work_dir, res_dir)
    mcp, client = create_server(ServerConfig(state_dir=state_dir, preview_size=128))
    try:
        # 1. Refresh catalog -> search -> inspect schema
        refreshed = _parse_text(await mcp.call_tool("sd_refresh_node_catalog", {}))
        assert refreshed["library_nodes"] == 1

        searched = _parse_text(await mcp.call_tool("sd_search_nodes", {"query": "tile generator"}))
        assert searched["count"] >= 1
        tile_uri = searched["results"][0]["type_uri"]
        assert "pattern_tile_generator.sbs#tile_generator" in tile_uri

        schema = _parse_text(await mcp.call_tool("sd_inspect_node_schema", {"type_uri": tile_uri}))
        assert schema["identifier"] == "tile_generator"

        # 2. Create package -> create second graph -> open graph -> set graph properties
        pkg_res = _parse_text(await mcp.call_tool("sd_create_package", {"template": "empty"}))
        pid = pkg_res["package_id"]
        pkg_rev = pkg_res["package_revision"]

        g_res = _parse_text(
            await mcp.call_tool(
                "sd_create_graph",
                {
                    "package_id": pid,
                    "name": "mossy_brick",
                    "expected_revision": pkg_rev,
                    "template": "empty",
                    "output_size": 512,
                },
            )
        )
        gid = g_res["graph_id"]
        rev = g_res["revision"]

        opened = _parse_text(await mcp.call_tool("sd_open_graph", {"graph_id": gid}))
        assert opened["opened"] is True
        assert opened["three_d_binding"] == "unverified"

        gprops = _parse_text(
            await mcp.call_tool(
                "sd_set_graph_properties",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "default_parent_size": 256,
                    "graph_type": "material",
                    "metadata": {"author": "TestAuthor"},
                },
            )
        )
        rev = gprops["revision"]
        assert gprops["updated"]["default_parent_size"] == [256, 256]
        assert gprops["updated"]["graph_type"] == "material"

        # 3. Setup PBR outputs
        pbr = _parse_text(
            await mcp.call_tool(
                "sd_setup_pbr_outputs",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "workflow": "metallic_roughness",
                    "channels": ["baseColor", "normal", "height"],
                },
            )
        )
        rev = pbr["revision"]
        assert set(pbr["outputs"].keys()) == {"baseColor", "normal", "height"}

        # 4. Declarative batch build: dry_run=True MUST NOT mutate revision
        batch_nodes = [
            {"ref": "base_col", "type": "sbs::compositing::uniform", "params": {"colorswitch": True}},
            {"ref": "lvl", "type": "sbs::compositing::levels", "params": {"levelinlow": 0.1}},
            {"ref": "norm", "type": "sbs::compositing::normal", "params": {"intensity": 2.0}},
        ]
        batch_conns = [
            {"from": "base_col.unique_filter_output", "to": "lvl.input1"},
            {
                "from": "lvl.unique_filter_output",
                "to": f"existing:{pbr['outputs']['height']}.inputNodeOutput",
            },
            {"from": "lvl.unique_filter_output", "to": "norm.input1"},
            {
                "from": "norm.unique_filter_output",
                "to": f"existing:{pbr['outputs']['normal']}.inputNodeOutput",
            },
            {
                "from": "base_col.unique_filter_output",
                "to": f"existing:{pbr['outputs']['baseColor']}.inputNodeOutput",
            },
        ]

        dry = _parse_text(
            await mcp.call_tool(
                "sd_build_graph_batch",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "dry_run": True,
                    "nodes": batch_nodes,
                    "connections": batch_conns,
                    "frame": {"title": "01 - Base Chain"},
                },
            )
        )
        assert dry["dry_run"] is True
        assert dry["valid"] is True
        assert dry["planned_nodes_count"] == 3
        # Confirm revision unchanged after dry_run
        assert _parse_text(await mcp.call_tool("sd_get_graph_summary", {"graph_id": gid}))["revision"] == rev

        # Commit batch (dry_run=False)
        committed = _parse_text(
            await mcp.call_tool(
                "sd_build_graph_batch",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "dry_run": False,
                    "nodes": batch_nodes,
                    "connections": batch_conns,
                    "frame": {"title": "01 - Base Chain"},
                    "comments": [{"parent_ref": "lvl", "text": "Contrast remap"}],
                },
            )
        )
        rev = committed["revision"]
        assert set(committed["created_nodes"].keys()) == {"base_col", "lvl", "norm"}
        assert committed["frame_id"] is not None
        assert len(committed["comment_ids"]) == 1

        # 5. Inspect node detail, run auto-layout, manage annotations
        detail = _parse_text(
            await mcp.call_tool(
                "sd_get_node_detail",
                {"graph_id": gid, "node_ids": [committed["created_nodes"]["lvl"]]},
            )
        )
        assert len(detail["nodes"]) == 1

        for selection in ([], ["missing"]):
            rejected = _parse_text(
                await mcp.call_tool(
                    "sd_auto_layout_graph", {"graph_id": gid, "expected_revision": rev, "node_ids": selection}
                )
            )
            assert rejected["error_type"] == "INVALID_PARAMS"
        laid = _parse_text(
            await mcp.call_tool(
                "sd_auto_layout_graph",
                {"graph_id": gid, "expected_revision": rev},
            )
        )
        rev = laid["revision"]
        assert laid["updated_nodes"] == 6
        assert laid["updated_frames"] == 1
        assert laid["size_source"] == "measured"

        # Update & delete annotation via session handle; second delete must fail STALE_TARGET
        upd_ann = _parse_text(
            await mcp.call_tool(
                "sd_manage_annotations",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "action": "update",
                    "annotation_id": committed["frame_id"],
                    "title": "01 - Renamed Frame",
                },
            )
        )
        rev = upd_ann["revision"]

        del_ann = _parse_text(
            await mcp.call_tool(
                "sd_manage_annotations",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "action": "delete",
                    "annotation_id": committed["frame_id"],
                },
            )
        )
        rev = del_ann["revision"]

        stale_ann = await mcp.call_tool(
            "sd_manage_annotations",
            {
                "graph_id": gid,
                "expected_revision": rev,
                "action": "delete",
                "annotation_id": committed["frame_id"],
            },
        )
        assert stale_ann.is_error
        assert _parse_text(stale_ann)["error_type"] == "STALE_TARGET"

        # 6. Contact sheet preview + NPY high-precision texture analysis
        sheet_res = await mcp.call_tool(
            "sd_preview_contact_sheet",
            {
                "graph_id": gid,
                "node_ids": [pbr["outputs"]["baseColor"], pbr["outputs"]["normal"], pbr["outputs"]["height"]],
                "tile_size": 128,
            },
        )
        assert not sheet_res.is_error
        sheet_meta = _parse_text(sheet_res)
        assert sheet_meta["grid"] == [2, 2]

        qa = _parse_text(
            await mcp.call_tool(
                "sd_analyze_texture",
                {
                    "graph_id": gid,
                    "node_id": pbr["outputs"]["height"],
                    "checks": ["histogram", "tiling", "pbr_range"],
                },
            )
        )
        assert qa["data_source"] == "raw_npy_v1"
        assert "histogram" in qa["checks"]
        assert "tiling" in qa["checks"]
        # Temp dir must be empty after analysis
        tmp_inst_dir = state_dir / "tmp" / plugin["instance_id"]
        assert list(tmp_inst_dir.iterdir()) == []

        # 7. Delete a node cleanly
        deleted = _parse_text(
            await mcp.call_tool(
                "sd_delete_nodes",
                {
                    "graph_id": gid,
                    "expected_revision": rev,
                    "node_ids": [committed["created_nodes"]["norm"]],
                },
            )
        )
        rev = deleted["revision"]
        assert deleted["deleted_count"] == 1

        # 8. Open an existing .sbs package from disk
        disk_sbs = work_dir / "existing.sbs"
        disk_sbs.write_text("<package/>", encoding="utf-8")
        opened_pkg = _parse_text(await mcp.call_tool("sd_open_package", {"file_path": str(disk_sbs)}))
        assert opened_pkg["package_id"]
        assert opened_pkg["already_open"] is False

        # 9. Verify MCP Resources and Prompts are registered and readable
        resources = await mcp.list_resources()
        res_uris = {str(r.uri) for r in resources}
        assert {
            "sd://workspace/status",
            "sd://graph/active/summary",
            "sd://catalog/atomic-nodes",
            "sd://catalog/categories",
            "sd://guides/pbr-best-practices",
            "sd://guides/api-conventions",
        } <= res_uris

        for resource in resources:
            contents = list(await mcp.read_resource(resource.uri))
            assert contents and contents[0].content
            if "/guides/" in str(resource.uri):
                assert "Generated from knowledge/" in contents[0].content
            else:
                assert isinstance(json.loads(contents[0].content), dict)

        prompts = await mcp.list_prompts()
        prompt_names = {p.name for p in prompts}
        assert {"create_pbr_material", "audit_and_fix_material", "expose_sbsar_controls"} <= prompt_names
    finally:
        client.close_all()
        plugin["server"].stop()
        plugin["dispatcher"].shutdown()


def test_knowledge_sync_check_has_zero_drift() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "sync_knowledge.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


@pytest.mark.asyncio
async def test_contact_sheet_rejects_mixed_revisions_and_cleans_files(tmp_path, monkeypatch):
    from PIL import Image

    mcp, client = create_server(ServerConfig(state_dir=tmp_path))
    root = tmp_path / "tmp" / "test"

    def export(method, params, instance_id=None):
        assert method == "preview.export_node_texture"
        tag = params["node_id"]
        rel = f"prev_{int(tag):016x}/preview.png"
        target = root / rel
        target.parent.mkdir(parents=True)
        Image.new("RGB", (10, 10)).save(target)
        return dict(instance_id="test", graph_id="graph", revision=tag, relative_path=rel)

    monkeypatch.setattr(client, "call", export)
    try:
        result = await mcp.call_tool(
            "sd_preview_contact_sheet", {"graph_id": "graph", "node_ids": ["1", "2"]}
        )
        assert result.is_error and _parse_text(result)["error_type"] == "STALE_TARGET"
        assert not list(root.iterdir())
    finally:
        client.close_all()
