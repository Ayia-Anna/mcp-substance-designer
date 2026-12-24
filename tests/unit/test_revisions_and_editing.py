from __future__ import annotations

from pathlib import Path

import pytest

from sd_mcp_bridge.handlers import build_handler_registry
from sd_mcp_bridge.protocol import BridgeRPCError, ErrorCode
from tests.fakes import FakeSDEnv


def _setup(tmp_path: Path):
    env = FakeSDEnv(allowed_roots=[tmp_path])
    handlers = build_handler_registry(instance_id="inst_test", env=env, state_dir=tmp_path / "state")
    created = handlers["workspace.create_package"](
        {"graph_name": "test_mat", "template": "empty"}
    )
    return env, handlers, created


def test_strict_revision_detects_manual_edits(tmp_path: Path) -> None:
    env, handlers, created = _setup(tmp_path)
    gid = created["graph_id"]
    rev0 = created["revision"]

    n1 = handlers["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::uniform", "expected_revision": rev0}
    )
    rev1 = n1["revision"]
    assert rev1 != rev0

    # Simulate user manually moving the node in Designer GUI (without calling MCP!)
    graph = env.ui_mgr.active_graph
    assert graph is not None
    node = graph.getNodeFromId(n1["node_id"])
    assert node is not None
    node.setPosition(env.make_float2(250.0, 100.0))

    # Submitting with stale rev1 must be rejected with STALE_TARGET
    with pytest.raises(BridgeRPCError) as exc:
        handlers["graph.create_node"](
            {"graph_id": gid, "type_uri": "sbs::compositing::blend", "expected_revision": rev1}
        )
    assert exc.value.code == ErrorCode.STALE_TARGET
    assert exc.value.data["current_revision"] != rev1


def test_disconnect_single_preserves_other_fanout_edges_and_all_clears_all(tmp_path: Path) -> None:
    _, handlers, created = _setup(tmp_path)
    gid = created["graph_id"]
    rev = created["revision"]

    # Create 1 source node and 5 downstream nodes (5-way fan-out)
    src = handlers["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::uniform", "expected_revision": rev}
    )
    rev = src["revision"]
    targets: list[str] = []
    for _ in range(5):
        t = handlers["graph.create_node"](
            {"graph_id": gid, "type_uri": "sbs::compositing::levels", "expected_revision": rev}
        )
        rev = t["revision"]
        targets.append(t["node_id"])

    conn_res = handlers["graph.connect_nodes"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "connections": [
                {
                    "from_node": src["node_id"],
                    "from_pin": "unique_filter_output",
                    "to_node": tid,
                    "to_pin": "input1",
                }
                for tid in targets
            ],
        }
    )
    rev = conn_res["revision"]

    # Disconnect exactly ONE edge in mode='single' -> other 4 MUST remain!
    disc1 = handlers["graph.disconnect_nodes"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "mode": "single",
            "connections": [
                {
                    "from_node": src["node_id"],
                    "from_pin": "unique_filter_output",
                    "to_node": targets[2],
                    "to_pin": "input1",
                }
            ],
        }
    )
    rev = disc1["revision"]
    assert disc1["disconnected_count"] == 1

    summary = handlers["workspace.get_graph_summary"]({"graph_id": gid})
    remaining_targets = {c["to_node"] for c in summary["connections"]}
    assert remaining_targets == {targets[0], targets[1], targets[3], targets[4]}

    # Now explicit mode='all' on source output pin clears the remaining 4 edges.
    disc_all = handlers["graph.disconnect_nodes"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "mode": "all",
            "connections": [
                {"node_id": src["node_id"], "pin_id": "unique_filter_output", "direction": "output"}
            ],
        }
    )
    assert disc_all["disconnected_count"] == 4
    summary2 = handlers["workspace.get_graph_summary"]({"graph_id": gid})
    assert summary2["connections"] == []


def test_annotations_function_only_outputsize_and_compensation(tmp_path: Path) -> None:
    env, handlers, created = _setup(tmp_path)
    gid = created["graph_id"]
    rev = created["revision"]

    out_res = handlers["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::output", "expected_revision": rev}
    )
    rev = out_res["revision"]
    uni_res = handlers["graph.create_node"](
        {"graph_id": gid, "type_uri": "sbs::compositing::uniform", "expected_revision": rev}
    )
    rev = uni_res["revision"]

    # Setting Output identifier/label via annotations succeeds
    ann_res = handlers["graph.set_node_parameters"](
        {
            "graph_id": gid,
            "expected_revision": rev,
            "updates": [
                {
                    "node_id": out_res["node_id"],
                    "annotations": {"identifier": "height", "label": "Height"},
                },
                {
                    "node_id": uni_res["node_id"],
                    "params": {
                        "$outputsize": {"mode": "absolute", "value": [1024, 1024]},
                    },
                },
            ],
        }
    )
    rev = ann_res["revision"]
    assert ann_res["updated"][0]["annotations"]["identifier"] == "height"
    assert ann_res["updated"][1]["params"]["$outputsize"] == [10, 10]
    assert ann_res["updated"][1]["inheritance"]["$outputsize"] == "absolute"

    # Non-power-of-two $outputsize must fail with TYPE_CONVERSION_ERROR and restore revision
    with pytest.raises(BridgeRPCError) as bad_sz:
        handlers["graph.set_node_parameters"](
            {
                "graph_id": gid,
                "expected_revision": rev,
                "updates": [
                    {
                        "node_id": uni_res["node_id"],
                        "params": {
                            "colorswitch": False,
                            "$outputsize": {"mode": "absolute", "value": [300, 300]},
                        },
                    }
                ],
            }
        )
    assert bad_sz.value.code == ErrorCode.TYPE_CONVERSION_ERROR
    assert bad_sz.value.data["rolled_back"] is True
    assert handlers["workspace.get_graph_summary"]({"graph_id": gid})["revision"] == rev

    # Function-only property rejected with FUNCTION_ONLY
    with pytest.raises(BridgeRPCError) as fn_err:
        handlers["graph.set_node_parameters"](
            {
                "graph_id": gid,
                "expected_revision": rev,
                "updates": [{"node_id": uni_res["node_id"], "params": {"fn_only_param": 0.5}}],
            }
        )
    assert fn_err.value.code == ErrorCode.FUNCTION_ONLY

    # Property controlled by an existing function graph cannot be silently overwritten
    graph = env.ui_mgr.active_graph
    assert graph is not None
    uni_node = graph.getNodeFromId(uni_res["node_id"])
    assert uni_node is not None
    uni_node.attach_fake_function_graph("outputcolor")
    rev = handlers["workspace.get_graph_summary"]({"graph_id": gid})["revision"]

    with pytest.raises(BridgeRPCError) as fg_err:
        handlers["graph.set_node_parameters"](
            {
                "graph_id": gid,
                "expected_revision": rev,
                "updates": [{"node_id": uni_res["node_id"], "params": {"outputcolor": [1, 0, 0, 1]}}],
            }
        )
    assert fg_err.value.code == ErrorCode.FUNCTION_ONLY


def test_save_package_modes_and_boundary_guard(tmp_path: Path) -> None:
    _, handlers, created = _setup(tmp_path)
    pid = created["package_id"]
    pkg_rev = created["package_revision"]

    # Unsaved package cannot use mode='save'
    with pytest.raises(BridgeRPCError) as exc:
        handlers["workspace.save_package"](
            {"package_id": pid, "mode": "save", "expected_revision": pkg_rev}
        )
    assert exc.value.code == ErrorCode.INVALID_PARAMS

    # Path outside allowed root rejected
    outside = tmp_path.parent / "escaped.sbs"
    with pytest.raises(BridgeRPCError) as esc:
        handlers["workspace.save_package"](
            {
                "package_id": pid,
                "mode": "save_as",
                "file_path": str(outside),
                "expected_revision": pkg_rev,
            }
        )
    assert esc.value.code == ErrorCode.PERMISSION_DENIED

    # save_as inside allowed root succeeds
    target = tmp_path / "mat.sbs"
    saved = handlers["workspace.save_package"](
        {
            "package_id": pid,
            "mode": "save_as",
            "file_path": str(target),
            "expected_revision": pkg_rev,
        }
    )
    assert Path(saved["saved_path"]).exists()
    pkg_rev = saved["revision"]

    # Overwrite refused by default
    with pytest.raises(BridgeRPCError) as ovw:
        handlers["workspace.save_package"](
            {
                "package_id": pid,
                "mode": "save_as",
                "file_path": str(target),
                "expected_revision": pkg_rev,
            }
        )
    assert ovw.value.code == ErrorCode.PERMISSION_DENIED

    # mode='copy' writes a copy while keeping original package_path unchanged
    copy_path = tmp_path / "mat_copy.sbs"
    copied = handlers["workspace.save_package"](
        {
            "package_id": pid,
            "mode": "copy",
            "file_path": str(copy_path),
            "expected_revision": pkg_rev,
        }
    )
    assert copy_path.exists()
    assert Path(copied["package_path"]) == target
