import json
import os

import numpy as np
import pytest
from sd_mcp_bridge.handlers import build_handler_registry
from sd_mcp_bridge.handlers.nodes import _resolve_library_resource
from sd_mcp_bridge.protocol import BridgeRPCError
from sd_mcp_bridge.revisions import HandleRegistry
from sd_mcp_server.catalog import NodeCatalog, SBSParseError, parse_sbs_file
from sd_mcp_server.dsl import compile_batch_plan
from sd_mcp_server.layout.dag_layout import compute_dag_layout
from sd_mcp_server.vision import analyze

from tests.fakes import FakeSDEnv

UNIFORM = "sbs::compositing::uniform"


@pytest.fixture
def editor(tmp_path):
    env = FakeSDEnv(allowed_roots=[tmp_path])
    handles = HandleRegistry(env)
    tools = build_handler_registry(instance_id="test", env=env, state_dir=tmp_path, handles=handles)
    start = tools["workspace.create_package"]({"graph_name": "scratch"})
    return tools, handles, {"graph_id": start["graph_id"], "expected_revision": start["revision"]}


def test_revision_includes_graph_metadata_type_and_color(editor):
    tools, _, args = editor
    for method, patch in [
        ("workspace.set_graph_properties", {"metadata": {"label": "new"}}),
        ("workspace.set_graph_properties", {"graph_type": "filter"}),
        ("graph.manage_annotations", {"action": "create_frame"}),
    ]:
        result = tools[method]({**args, **patch})
        assert args["expected_revision"] != result["revision"]
        args["expected_revision"] = result["revision"]
    update = dict(args, action="update", annotation_id=result["annotation_id"], color=[1, 0, 0, 1])
    changed = tools["graph.manage_annotations"](update)
    assert changed["revision"] != args["expected_revision"]
    with pytest.raises(BridgeRPCError) as stale:
        tools["graph.manage_annotations"](update)
    assert stale.value.error_type == "STALE_TARGET"


def test_preflight_does_not_acknowledge_failed_recovery(editor):
    tools, handles, args = editor
    handles.needs_review.add(args["graph_id"])
    summary = tools["workspace.get_graph_summary"]
    assert summary(dict(args, internal_preflight=True))["warnings"]
    with pytest.raises(BridgeRPCError) as err:
        tools["graph.create_node"](dict(args, type_uri=UNIFORM))
    assert err.value.error_type == "RECOVERY_INCOMPLETE"
    assert summary(args)["warnings"]
    assert tools["graph.create_node"](dict(args, type_uri=UNIFORM))["node_id"]


@pytest.mark.parametrize(
    "patch",
    [
        {"position": [1]},
        {"position": ["x", 0]},
        {"inheritance": "bad"},
        {"params": {"$outputsize": {"mode": "relative_to_input", "value": [1, 0]}}},
        {"ref": "foo.bar"},
    ],
)
def test_invalid_batch_returns_report(tmp_path, patch):
    plan = compile_batch_plan(
        nodes=[{"ref": "a", "type": UNIFORM, **patch}],
        connections=[],
        graph_summary={},
        catalog=NodeCatalog(tmp_path),
    )
    assert not plan["valid"] and plan["conflicts"] and plan["compiled_payload"] is None


def test_dry_run_rejects_invalid_parent_and_absent_pins(tmp_path):
    plan = compile_batch_plan(
        nodes=[{"ref": "a", "type": UNIFORM}, {"ref": "b", "type": UNIFORM}],
        connections=[{"from": "a", "to": "b.fake"}],
        comments=[{"parent_ref": "missing"}],
        graph_summary={},
        catalog=NodeCatalog(tmp_path),
    )
    assert not plan["valid"] and len(plan["conflicts"]) == 2


def test_pinned_position_and_large_obstacle(tmp_path):
    plan = compile_batch_plan(
        nodes=[{"ref": "a", "type": UNIFORM, "position": [-3000, 0]}, {"ref": "b", "type": UNIFORM}],
        connections=[],
        frame={},
        graph_summary={},
        catalog=NodeCatalog(tmp_path),
    )
    assert plan["compiled_payload"]["frame"]["position"][0] < -3000
    layout = compute_dag_layout([{"id": "a"}], [], fixed_obstacles=[(0, 0, 300, 30000)])
    assert layout["positions"]["a"][1] >= 30016


def test_catalog_invalidates_same_fingerprint_after_root_change(tmp_path):
    cat = NodeCatalog(tmp_path / "state")
    for name in ["aaa", "bbb"]:
        folder = tmp_path / name
        folder.mkdir()
        path = folder / "lib.sbs"
        path.write_text(f'<package><content><graph><identifier v="{name}"/></graph></content></package>')
        os.utime(path, (10000, 10000))
        assert cat.refresh({"builtin": folder})["files_scanned"] == 1
    assert cat.get_entry("library://builtin/lib.sbs#bbb")
    assert not cat.get_entry("library://builtin/lib.sbs#aaa")


def test_xml_utf16_dtd_and_nonlocal_uri_are_rejected(tmp_path):
    path = tmp_path / "bad.sbs"
    path.write_bytes("<!DOCTYPE package><package/>".encode("utf-16"))
    with pytest.raises(SBSParseError):
        parse_sbs_file(path)
    with pytest.raises(BridgeRPCError, match="package-local"):
        _resolve_library_resource(FakeSDEnv(), "library://builtin/x.sbs#foo%3Fdependency%3D123")


def test_npy_header_excluded_from_pixel_budget(tmp_path, monkeypatch):
    path = tmp_path / "data.npy"
    arr = np.zeros((4, 4, 2), dtype=np.uint8)
    arr[:, :, 1] = 255
    np.save(path, arr)
    monkeypatch.setattr(analyze, "MAX_NPY_FILE_BYTES", arr.nbytes)
    loaded = analyze.load_validated_npy(path)
    result = analyze.analyze_npy_array(loaded, checks=["pbr_range"])
    assert result["checks"]["pbr_range"]["mean"] == 0
    monkeypatch.setattr(analyze, "MAX_NPY_FILE_BYTES", arr.nbytes - 1)
    with pytest.raises(analyze.BridgeRPCError):
        analyze.load_validated_npy(path)


def test_analysis_nonfinite_and_extreme_samples():
    arr = np.full((65, 67, 3), np.finfo(np.float32).max, dtype=np.float32)
    arr[0, 0] *= -1
    result = analyze.analyze_npy_array(arr, checks=["histogram", "normal", "tiling"])
    json.dumps(result, allow_nan=False)
    arr.fill(np.nan)
    assert not analyze.analyze_npy_array(arr, checks=["tiling"])["checks"]["tiling"]["likely_seamless"]


def test_pbr_output_preserves_existing_identifier_and_rejects_duplicates(editor):
    tools, handles, args = editor
    setup = tools["graph.setup_pbr_outputs"]
    with pytest.raises(BridgeRPCError):
        setup(dict(args, channels=["height", "height"]))
    first = setup(dict(args, channels=["height"]))
    node_id = first["outputs"]["height"]
    renamed = tools["graph.set_node_parameters"](
        dict(
            args,
            expected_revision=first["revision"],
            updates=[{"node_id": node_id, "annotations": {"identifier": "custom_height"}}],
        )
    )
    again = setup(dict(args, channels=["height"], expected_revision=renamed["revision"]))
    assert again["outputs"] == first["outputs"] and again["created_count"] == 0
    assert tools["workspace.get_graph_summary"](args)["outputs"][0]["identifier"] == "custom_height"


def test_batch_rejects_duplicate_destination_before_mutation(editor):
    tools, _, args = editor
    edge = {"from_ref": "a", "to_ref": "b", "to_pin": "input1"}
    with pytest.raises(BridgeRPCError, match="Duplicate"):
        tools["graph.build_batch"](
            dict(
                args,
                nodes=[{"ref": "a", "type": UNIFORM}, {"ref": "b", "type": "sbs::compositing::levels"}],
                connections=[edge, edge],
            )
        )
    assert tools["workspace.get_graph_summary"](args)["revision"] == args["expected_revision"]


def test_normal_check_accumulates_across_chunks():
    arr = np.full((129, 1, 3), [0.5, 0.5, 1.0], dtype=np.float32)
    arr[-1, 0, 2] = 0
    stats = analyze.analyze_npy_array(arr, checks=["normal"])["checks"]["normal"]
    assert stats["z_non_positive_pct"] == 0.78 and not stats["valid"]
