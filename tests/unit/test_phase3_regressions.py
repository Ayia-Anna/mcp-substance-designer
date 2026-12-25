import os
from pathlib import Path

import pytest

from sd_mcp_bridge.handlers.phase3 import _validate_svg
from sd_mcp_bridge.protocol import BridgeRPCError, ErrorCode
from tests.fakes import FakeFunctionNode, FakeSBSARExporter, FakeSDValue, FakeTexture
from tests.unit.test_phase3_features import _setup


def test_expose_preserves_value_and_tracks_annotation_edits(tmp_path):
    env, _, _, tools, created = _setup(tmp_path)
    graph = env.ui_mgr.active_graph
    gid = created["graph_id"]
    lvl = tools["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::levels", "expected_revision": created["revision"]}
    )
    graph.getNodeFromId(lvl["node_id"]).setInputPropertyValueFromId("levelinlow", FakeSDValue(0.35))

    def revision():
        return tools["graph.manage_presets"]({"action": "list", "graph_id": gid})["revision"]

    exposed = tools["graph.expose_parameter"](
        {
            "graph_id": gid,
            "node_id": lvl["node_id"],
            "param_id": "levelinlow",
            "expected_revision": revision(),
            "expose_id": "wear",
            "label": "Wear",
        }
    )
    prop = graph.getPropertyFromId("wear", env.get_property_category().Input)
    assert graph.getPropertyValue(prop).get() == pytest.approx(0.35)
    graph.setPropertyAnnotationValueFromId(prop, "label", FakeSDValue("Changed"))
    assert revision() != exposed["revision"]


def test_unavailable_texture_does_not_create_directory(tmp_path, monkeypatch):
    env, _, _, tools, created = _setup(tmp_path)
    monkeypatch.setattr(env.ui_mgr.active_graph, "compute", lambda: None)
    with pytest.raises(BridgeRPCError) as missing:
        tools["export.bitmaps"]({"graph_id": created["graph_id"], "output_dir": str(tmp_path / "maps")})
    assert missing.value.code == ErrorCode.PREVIEW_UNAVAILABLE
    assert not (tmp_path / "maps").exists()


def test_unknown_channel_fails_before_compute(tmp_path, monkeypatch):
    env, _, _, tools, created = _setup(tmp_path)
    monkeypatch.setattr(env.ui_mgr.active_graph, "compute", lambda: pytest.fail("unexpected compute"))
    directory = tmp_path / "maps"
    with pytest.raises(BridgeRPCError, match="Unknown output"):
        tools["export.bitmaps"](
            {"graph_id": created["graph_id"], "channels": ["height", "typo"], "output_dir": str(directory)}
        )
    assert not directory.exists()


@pytest.mark.parametrize("failure", ["save", "commit"])
def test_bitmap_failure_preserves_all_originals(tmp_path, monkeypatch, failure):
    _, _, _, tools, created = _setup(tmp_path)
    directory = tmp_path / "maps"
    params = {
        "graph_id": created["graph_id"],
        "channels": ["baseColor", "height"],
        "output_dir": str(directory),
    }
    paths = [Path(entry["path"]) for entry in tools["export.bitmaps"](params)["files"]]
    originals = {path: path.name.encode() for path in paths}
    for path, data in originals.items():
        path.write_bytes(data)
    with pytest.raises(BridgeRPCError):
        tools["export.bitmaps"](params)
    save, replace = FakeTexture.save, os.replace

    def save_or_fail(self, filename, outputColorSpace=""):
        if failure == "save" and Path(filename).name == paths[1].name:
            raise OSError("disk full")
        save(self, filename, outputColorSpace)

    def replace_or_fail(src, dest):
        if failure == "commit" and dest == paths[1]:
            raise OSError("busy")
        replace(src, dest)

    monkeypatch.setattr(FakeTexture, "save", save_or_fail)
    monkeypatch.setattr(os, "replace", replace_or_fail)
    with pytest.raises(BridgeRPCError, match="Export failed"):
        tools["export.bitmaps"]({**params, "allow_overwrite": True})
    assert {path: path.read_bytes() for path in directory.iterdir()} == originals


@pytest.mark.parametrize("empty", [False, True])
def test_silent_sbsar_failure_cannot_reuse_existing_file(tmp_path, monkeypatch, empty):
    _, _, _, tools, created = _setup(tmp_path)
    path = tmp_path / "material.sbsar"
    path.write_bytes(b"original")
    monkeypatch.setattr(
        FakeSBSARExporter,
        "exportPackageToSBSAR",
        lambda self, pkg, filename: Path(filename).touch() if empty else None,
    )
    with pytest.raises(BridgeRPCError, match="no data"):
        tools["export.publish_sbsar"](
            {
                "package_id": created["package_id"],
                "output_path": str(path),
                "allow_overwrite": True,
                "expected_revision": tools["workspace.list_packages"]({})["packages"][0]["revision"],
            }
        )
    assert path.read_bytes() == b"original"


def test_function_rollback_existing_binding_and_revision(tmp_path, monkeypatch):
    env, _, _, tools, created = _setup(tmp_path)
    graph = env.ui_mgr.active_graph
    gid = created["graph_id"]
    lvl = tools["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::levels", "expected_revision": created["revision"]}
    )
    node = graph.getNodeFromId(lvl["node_id"])
    prop = node.getPropertyFromId("levelinlow", env.get_property_category().Input)
    params = {
        "graph_id": gid,
        "node_id": lvl["node_id"],
        "param_id": "levelinlow",
        "expected_revision": lvl["revision"],
        "expression_ast": {"op": "const", "value": 0.2},
    }
    edit = tools["graph.edit_function_graph"]
    with monkeypatch.context() as patch:
        patch.setattr(FakeFunctionNode, "newPropertyConnectionFromId", lambda *args: None)
        with pytest.raises(BridgeRPCError) as rejected:
            edit({**params, "expression_ast": {"op": "neg", "a": params["expression_ast"]}})
        assert rejected.value.code == ErrorCode.PIN_TYPE_MISMATCH
        assert node.getPropertyGraph(prop) is None
    params["expected_revision"] = edit(params)["revision"]
    fn = node.getPropertyGraph(prop)
    with pytest.raises(BridgeRPCError) as existing:
        edit(params)
    assert existing.value.code == ErrorCode.FUNCTION_ONLY
    with pytest.raises(BridgeRPCError):
        tools["graph.expose_parameter"]({**params, "replace_function": True, "expose_id": "unsafe"})
    assert node.getPropertyGraph(prop) is fn
    fn.getOutputNodes()[0].setInputPropertyValueFromId("__constant__", FakeSDValue(0.9))
    with pytest.raises(BridgeRPCError) as stale:
        tools["graph.generate_thumbnail"](params)
    assert stale.value.code == ErrorCode.STALE_TARGET


def test_python_full_review_revocation_and_failures(tmp_path):
    _, _, perms, tools, _ = _setup(tmp_path)

    def execute(params):
        return tools["developer.execute_python"]({"transport": "stdio", **params})

    perms.set_allow_execute_python(True)
    source = "#" * 600 + "\nresult = 42"
    seen = []

    def approve(code, digest):
        seen.append(code)
        perms.set_allow_execute_python(False)
        perms.set_allow_execute_python(True)
        return True

    perms.set_approval_callback(approve)
    with pytest.raises(BridgeRPCError):
        execute({"code": source})
    assert seen == [source]
    perms.set_approval_callback(lambda *_: "no")
    with pytest.raises(BridgeRPCError):
        execute({"code": source})
    perms.set_approval_callback(lambda *_: True)
    with pytest.raises(BridgeRPCError) as missing:
        tools["developer.execute_python"]({"code": source})
    assert missing.value.code == ErrorCode.PERMISSION_DENIED
    for code in ["raise SystemExit(2)", "result = [object()]", "result = float('nan')"]:
        with pytest.raises(BridgeRPCError):
            execute({"code": code})
        assert perms.get_audit_log()[-1]["outcome"] == "failed"
    assert len(execute({"code": "print('a' * 40000)"})["stdout"]) == 16384
    with pytest.raises(BridgeRPCError):
        execute({"code": "#" + "中" * 30000})


@pytest.mark.parametrize(
    "body",
    [
        '<image href="../outside.png"/>',
        '<image href="&#104;ttps://example.org"/>',
        '<rect fill="url(//example.org)"/>',
        "<script/>",
        '<g onload="x"/>',
        '<style>@import "other.css"</style>',
    ],
)
def test_static_svg_only(tmp_path, body):
    path = tmp_path / "test.svg"
    path.write_text(f"<svg>{body}</svg>", encoding="utf-8")
    with pytest.raises(BridgeRPCError) as denied:
        _validate_svg(path)
    assert denied.value.code == ErrorCode.PERMISSION_DENIED
    path.write_text('<svg><use href="#local"/></svg>', encoding="utf-8")
    _validate_svg(path)


def test_approval_dialog_failure_is_not_reported_as_user_decline():
    from sd_mcp_bridge.handlers.python_exec import PermissionController

    def broken_dialog(*_):
        raise RuntimeError("private dialog content")

    permissions = PermissionController(allow_execute_python=True, approval_callback=broken_dialog)
    with pytest.raises(BridgeRPCError) as failure:
        permissions.authorize_python_execution("pass", transport="stdio")
    assert failure.value.code == ErrorCode.PERMISSION_DENIED
    assert failure.value.data["reason"] == "approval_dialog_error"
    assert "private" not in str(failure.value)
