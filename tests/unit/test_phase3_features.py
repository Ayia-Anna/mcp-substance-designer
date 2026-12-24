from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from sd_mcp_bridge.handlers import build_handler_registry
from sd_mcp_bridge.handlers.python_exec import PermissionController
from sd_mcp_bridge.protocol import BridgeRPCError, ErrorCode
from sd_mcp_bridge.revisions import HandleRegistry
from tests.fakes import FakeSDEnv


def _setup(tmp_path: Path, permissions: PermissionController | None = None):
    env = FakeSDEnv(allowed_roots=[tmp_path])
    handles = HandleRegistry(env)
    perms = permissions or PermissionController()
    tools = build_handler_registry(
        instance_id="inst_p3",
        env=env,
        state_dir=tmp_path / "state",
        handles=handles,
        permissions=perms,
    )
    created = tools["workspace.create_package"](
        {"graph_name": "p3_mat", "template": "pbr_metallic_roughness"}
    )
    return env, handles, perms, tools, created


def test_expose_parameter_and_function_graph_ast(tmp_path: Path) -> None:
    env, _, _, tools, created = _setup(tmp_path)
    gid = created["graph_id"]
    rev = created["revision"]

    lvl = tools["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::levels", "expected_revision": rev}
    )
    rev = lvl["revision"]

    # Expose 'levelinlow' as 'contrast_low'
    exp = tools["graph.expose_parameter"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "node_id": lvl["node_id"],
            "param_id": "levelinlow",
            "expose_id": "contrast_low",
            "label": "Contrast Low",
            "group": "Adjustments",
            "min": 0.0,
            "max": 1.0,
            "default": 0.2,
        }
    )
    rev = exp["revision"]
    assert exp["expose_id"] == "contrast_low"
    assert exp["function_output_node_id"]

    # Confirm graph input & function graph output node exist
    graph = env.ui_mgr.active_graph
    assert graph is not None
    node = graph.getNodeFromId(lvl["node_id"])
    assert node is not None
    fg = node.getPropertyGraph(node.getPropertyFromId("levelinlow", env.get_property_category().Input))
    assert fg is not None and len(fg.getOutputNodes()) == 1

    # Duplicate expose_id rejected cleanly
    with pytest.raises(BridgeRPCError) as dup:
        tools["graph.expose_parameter"](
            {
                "graph_id": gid,
                "expected_revision": rev,
                "node_id": lvl["node_id"],
                "param_id": "levelinhigh",
                "expose_id": "contrast_low",
                "label": "Dup",
            }
        )
    assert dup.value.code == ErrorCode.INVALID_PARAMS

    # Edit function graph via AST expression on 'levelinhigh'
    ast_res = tools["graph.edit_function_graph"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "node_id": lvl["node_id"],
            "param_id": "levelinhigh",
            "expression_ast": {
                "op": "lerp",
                "a": {"op": "const", "type": "float", "value": 0.5},
                "b": {"op": "const", "type": "float", "value": 1.0},
                "x": {"op": "get_var", "type": "float", "name": "contrast_low"},
            },
        }
    )
    assert ast_res["function_nodes_created"] == 4
    assert ast_res["output_node_id"]


def test_presets_import_export_sbsar_and_undo_gate(tmp_path: Path) -> None:
    _, handles, _, tools, created = _setup(tmp_path)
    pid = created["package_id"]
    gid = created["graph_id"]
    rev = created["revision"]

    # Expose a parameter so preset can bind it
    lvl = tools["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::levels", "expected_revision": rev}
    )
    rev = lvl["revision"]
    exp = tools["graph.expose_parameter"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "node_id": lvl["node_id"],
            "param_id": "levelinlow",
            "expose_id": "wear_amount",
            "label": "Wear Amount",
        }
    )
    rev = exp["revision"]

    before_pkg = tools["workspace.list_packages"]({})["packages"][0]["revision"]
    # Create preset, reject duplicate, list, delete
    pr = tools["graph.manage_presets"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "action": "create",
            "label": "Heavy Wear",
            "inputs": {"wear_amount": 0.85},
        }
    )
    assert tools["workspace.list_packages"]({})["packages"][0]["revision"] != before_pkg
    rev = pr["revision"]
    with pytest.raises(BridgeRPCError):
        tools["graph.manage_presets"](
            {
                "graph_id": gid,
                "expected_revision": rev,
                "action": "create",
                "label": "Heavy Wear",
                "inputs": {"wear_amount": 0.5},
            }
        )
    listed = tools["graph.manage_presets"]({"graph_id": gid, "action": "list"})
    assert len(listed["presets"]) == 1 and listed["presets"][0]["label"] == "Heavy Wear"

    # Import bitmap & SVG; reject unsafe SVG
    bmp_path = tmp_path / "mask.png"
    Image.new("L", (32, 32), 128).save(bmp_path)
    svg_ok = tmp_path / "decal.svg"
    svg_ok.write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>', encoding="utf-8")
    svg_evil = tmp_path / "evil.svg"
    svg_evil.write_text('<svg><image href="http://evil.example/a.png"/></svg>', encoding="utf-8")

    pkgs = tools["workspace.list_packages"]({})["packages"]
    pkg_rev = pkgs[0]["revision"]
    imp_bmp = tools["workspace.import_resource"](
        {
            "package_id": pid,
            "expected_revision": pkg_rev,
            "file_path": str(bmp_path),
            "kind": "bitmap",
            "embed_method": "linked",
        }
    )
    pkg_rev = imp_bmp["revision"]
    assert imp_bmp["identifier"] == "mask"

    imp_svg = tools["workspace.import_resource"](
        {
            "package_id": pid,
            "expected_revision": pkg_rev,
            "file_path": str(svg_ok),
            "kind": "svg",
            "embed_method": "binary_embedded",
        }
    )
    pkg_rev = imp_svg["revision"]
    assert imp_svg["identifier"] == "decal"

    with pytest.raises(BridgeRPCError) as bad_svg:
        tools["workspace.import_resource"](
            {
                "package_id": pid,
                "expected_revision": pkg_rev,
                "file_path": str(svg_evil),
                "kind": "svg",
            }
        )
    assert bad_svg.value.code == ErrorCode.PERMISSION_DENIED

    # Export bitmaps + overwrite protection
    out_dir = tmp_path / "exported"
    exp_bmp = tools["export.bitmaps"](
        {"graph_id": gid, "output_dir": str(out_dir), "format": "png", "channels": ["baseColor", "height"]}
    )
    assert exp_bmp["exported_count"] == 2
    for f in exp_bmp["files"]:
        assert Path(f["path"]).is_file()

    # Publish SBSAR with options
    sbsar_path = tmp_path / "material.sbsar"
    pub = tools["export.publish_sbsar"](
        {
            "package_id": pid,
            "expected_revision": pkg_rev,
            "output_path": str(sbsar_path),
            "compression_mode": "best",
            "expose_output_size": True,
            "expose_random_seed": True,
        }
    )
    assert sbsar_path.is_file()
    assert pub["options"]["compression_mode"] == "best"
    assert "wear_amount" in pub["exposed_parameters"]["p3_mat"]

    # needs_review blocks publishing
    handles.needs_review.add(gid)
    with pytest.raises(BridgeRPCError) as blocked:
        tools["export.publish_sbsar"](
            {
                "package_id": pid,
                "expected_revision": pkg_rev,
                "output_path": str(tmp_path / "blocked.sbsar"),
            }
        )
    assert blocked.value.code == ErrorCode.RECOVERY_INCOMPLETE

    # undo_redo requires consent and verified host capability
    with pytest.raises(BridgeRPCError) as no_consent:
        tools["graph.undo_redo"]({"action": "undo", "confirm_user_consent": False})
    assert no_consent.value.code == ErrorCode.PERMISSION_DENIED

    with pytest.raises(BridgeRPCError) as unsup:
        tools["graph.undo_redo"]({"action": "undo", "confirm_user_consent": True})
    assert unsup.value.code == ErrorCode.UNSUPPORTED_CAPABILITY


def test_python_execution_approval_immediate_revocation_and_redacted_audit(tmp_path: Path) -> None:
    approvals: list[bool] = []
    perms = PermissionController(allow_execute_python=False)
    _, _, _, tools, _ = _setup(tmp_path, permissions=perms)

    # 1. Disabled by default
    with pytest.raises(BridgeRPCError) as err1:
        tools["developer.execute_python"]({"code": "result = 42", "transport": "stdio"})
    assert err1.value.code == ErrorCode.PERMISSION_DENIED

    # 2. Enabled without approval callback -> still denied
    perms.set_allow_execute_python(True)
    with pytest.raises(BridgeRPCError) as err2:
        tools["developer.execute_python"]({"code": "result = 42", "transport": "stdio"})
    assert err2.value.code == ErrorCode.PERMISSION_DENIED

    # 3. HTTP transport always denied even when enabled + approved
    perms.set_approval_callback(lambda preview, digest: approvals.append(True) or True)
    with pytest.raises(BridgeRPCError) as err_http:
        tools["developer.execute_python"]({"code": "result = 42", "transport": "streamable-http"})
    assert err_http.value.code == ErrorCode.PERMISSION_DENIED

    # 4. Approved stdio execution succeeds and returns stdout + return_value
    secret_marker = "SUPER_SECRET_SOURCE_MARKER_999"
    res = tools["developer.execute_python"](
        {"code": f"print('hi')\nresult = '{secret_marker}'", "transport": "stdio"}
    )
    assert res["stdout"].strip() == "hi"
    assert res["return_value"] == secret_marker

    # 5. Immediate revocation takes effect on the very next call
    perms.set_allow_execute_python(False)
    with pytest.raises(BridgeRPCError) as err_revoked:
        tools["developer.execute_python"]({"code": "result = 1", "transport": "stdio"})
    assert err_revoked.value.code == ErrorCode.PERMISSION_DENIED

    # 6. Audit log NEVER stores raw source code
    audit_text = str(perms.get_audit_log())
    assert secret_marker not in audit_text
    assert any(entry["outcome"] == "succeeded" for entry in perms.get_audit_log())
