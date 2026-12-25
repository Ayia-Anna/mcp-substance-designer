from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sd_mcp_bridge.handlers import build_handler_registry
from sd_mcp_bridge.handlers.python_exec import PermissionController
from sd_mcp_bridge.instances import InstanceRegistry
from sd_mcp_bridge.main_dispatcher import MainThreadDispatcher
from sd_mcp_bridge.operations import OperationStore
from sd_mcp_bridge.rpc_server import PluginRPCServer
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from tests.fakes import FakePixmap, FakeSDEnv


def _parse_text(res: Any) -> dict[str, Any]:
    content = res.content if hasattr(res, "content") else res[0]
    texts = [c for c in content if getattr(c, "type", None) == "text"]
    assert texts
    return json.loads(texts[-1].text)


def _start_plugin(state_dir: Path, work_dir: Path) -> dict[str, Any]:
    env = FakeSDEnv(allowed_roots=[work_dir])
    perms = PermissionController(allow_execute_python=False)
    registry = InstanceRegistry(state_dir=state_dir)
    iid = InstanceRegistry.generate_instance_id()
    tok = InstanceRegistry.generate_auth_token()
    handlers = build_handler_registry(
        instance_id=iid, env=env, state_dir=state_dir, permissions=perms
    )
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
    return {
        "env": env,
        "permissions": perms,
        "instance_id": iid,
        "dispatcher": dispatcher,
        "server": srv,
    }


@pytest.mark.asyncio
async def test_phase3_viewport_capture_fallback_delivery_and_developer_revocation(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    plugin = _start_plugin(state_dir, work_dir)

    # Enable optional developer tool over stdio -> 46 core + 1 developer = 47 tools
    cfg = ServerConfig(state_dir=state_dir, enable_developer_tools=True)
    mcp, client = create_server(cfg)
    try:
        tools = await mcp.list_tools()
        assert len(tools) == 47
        assert "sd_execute_python" in {t.name for t in tools}

        # 1. Create PBR package & graph
        created = _parse_text(
            await mcp.call_tool(
                "sd_create_package",
                {"graph_name": "delivery_mat", "template": "pbr_metallic_roughness"},
            )
        )
        pid = created["package_id"]
        gid = created["graph_id"]
        rev = created["revision"]

        # 2. Live 3D viewport capture succeeds & cleans up temp dir
        cap_ok = await mcp.call_tool("sd_capture_viewport", {"target": "3d_view", "max_width": 256})
        assert not cap_ok.is_error
        cap_meta = _parse_text(cap_ok)
        assert cap_meta["fallback_used"] is False
        assert cap_meta["returned_size"][0] == 256
        tmp_inst_dir = state_dir / "tmp" / plugin["instance_id"]
        assert list(tmp_inst_dir.iterdir()) == []

        view = plugin["env"].ui_mgr.main_window.view_3d
        info = _parse_text(await mcp.call_tool("sd_get_3d_view_state", {"diagnostics": True}))
        assert info["visible"] and not info["framebuffer_api"] and not info["scene_controls"]
        assert (await mcp.call_tool("sd_render_viewport", {})).is_error
        view.grabFramebuffer = lambda: FakePixmap()
        frame = await mcp.call_tool("sd_render_viewport", {"max_width": 256})
        assert _parse_text(frame)["capture_method"] == "opengl_grab_framebuffer"
        assert _parse_text(frame)["returned_size"][0] == 256
        view.grabFramebuffer = lambda: FakePixmap(color=(0, 0, 0, 255))
        assert (await mcp.call_tool("sd_render_viewport", {})).is_error
        del view.grabFramebuffer
        view.grab = lambda: FakePixmap(color=(0, 0, 0, 255))
        blank = await mcp.call_tool("sd_capture_viewport", {"graph_id": gid})
        assert _parse_text(blank)["fallback_used"] is True
        assert "blank" in _parse_text(blank)["capture_fallback_reason"]
        strict = await mcp.call_tool("sd_capture_viewport", {"fallback_contact_sheet": False})
        assert strict.is_error
        assert _parse_text(strict)["error_type"] == "PREVIEW_UNAVAILABLE"
        assert list(tmp_inst_dir.iterdir()) == []
        del view.grab

        # 3. Hide 3D view widget -> automatic fallback to PBR contact sheet!
        plugin["env"].ui_mgr.main_window.view_3d._visible = False
        cap_fb = await mcp.call_tool(
            "sd_capture_viewport",
            {"target": "3d_view", "graph_id": gid, "fallback_contact_sheet": True},
        )
        assert not cap_fb.is_error
        fb_meta = _parse_text(cap_fb)
        assert fb_meta["fallback_used"] is True
        assert "hidden or minimized" in fb_meta["capture_fallback_reason"]
        assert len(fb_meta["tiles"]) == 4

        async def presets(action, **kwargs):
            return await mcp.call_tool("sd_manage_presets", {"graph_id": gid, "action": action, **kwargs})

        assert _parse_text(await presets("list"))["presets"] == []
        saved = _parse_text(await presets("create", label="Metal", inputs={}, expected_revision=rev))
        assert saved["revision"] != rev
        assert _parse_text(await presets("list"))["presets"][0]["label"] == "Metal"
        assert (await presets("delete", label="Metal", expected_revision=rev)).is_error
        rev = _parse_text(await presets("delete", label="Metal", expected_revision=saved["revision"]))["revision"]

        # 4. Async thumbnail generation via sd_set_graph_properties
        thumb = _parse_text(
            await mcp.call_tool(
                "sd_set_graph_properties",
                {"graph_id": gid, "expected_revision": rev, "generate_thumbnail": True},
            )
        )
        assert thumb["thumbnail"]["status"] == "finished"
        assert thumb["thumbnail"]["operation_id"]

        # 5. Export bitmaps & publish SBSAR
        bmp_res = _parse_text(
            await mcp.call_tool(
                "sd_export_bitmaps",
                {"graph_id": gid, "output_dir": str(work_dir / "tex"), "format": "png"},
            )
        )
        assert bmp_res["exported_count"] == 6

        pkgs = _parse_text(await mcp.call_tool("sd_list_packages", {}))["packages"]
        sbsar_res = _parse_text(
            await mcp.call_tool(
                "sd_publish_sbsar",
                {
                    "package_id": pid,
                    "expected_revision": pkgs[0]["revision"],
                    "output_path": str(work_dir / "delivery_mat.sbsar"),
                    "compression_mode": "auto",
                },
            )
        )
        assert Path(sbsar_res["output_path"]).is_file()

        # 6. Developer sd_execute_python: denied -> approved -> immediately revoked
        denied = await mcp.call_tool("sd_execute_python", {"code": "result = 1 + 1"})
        assert denied.is_error
        assert _parse_text(denied)["error_type"] == "PERMISSION_DENIED"

        plugin["permissions"].set_allow_execute_python(True)
        plugin["permissions"].set_approval_callback(lambda preview, digest: True)
        ok_py = _parse_text(await mcp.call_tool("sd_execute_python", {"code": "result = 2 + 3"}))
        assert ok_py["return_value"] == 5

        # Revoke permission in Designer -> cached client tool immediately blocked!
        plugin["permissions"].set_allow_execute_python(False)
        revoked = await mcp.call_tool("sd_execute_python", {"code": "result = 9"})
        assert revoked.is_error
        assert _parse_text(revoked)["error_type"] == "PERMISSION_DENIED"
    finally:
        client.close_all()
        plugin["server"].stop()
        plugin["dispatcher"].shutdown()
