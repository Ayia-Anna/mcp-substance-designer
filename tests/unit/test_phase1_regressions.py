from __future__ import annotations

import socket
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from PIL import Image

from scripts import install_plugin
from sd_mcp_bridge import protocol
from sd_mcp_bridge.handlers import build_handler_registry
from sd_mcp_bridge.instances import InstanceRegistry
from sd_mcp_bridge.main_dispatcher import MainThreadDispatcher
from sd_mcp_bridge.operations import OperationStore
from sd_mcp_bridge.protocol import BridgeRPCError, ErrorCode
from sd_mcp_bridge.revisions import HandleRegistry
from sd_mcp_bridge.rpc_server import PluginRPCServer
from sd_mcp_bridge.sd_value_codec import SDValueCodec
from sd_mcp_server import protocol as client_protocol
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.rpc_client import BridgeClientManager
from sd_mcp_server.vision.preview import load_preview_image_and_stats
from tests.fakes import FakeConnection, FakeInt2, FakeSDEnv, FakeSDValue, FakeTexture


@pytest.fixture
def scene(tmp_path):
    env = FakeSDEnv(allowed_roots=[tmp_path])
    handlers = build_handler_registry(instance_id="test", env=env, state_dir=tmp_path)
    created = handlers["workspace.create_package"]({"graph_name": "scratch"})
    graph = env.ui_mgr.active_graph
    return env, handlers, graph, created["graph_id"]


def revision(handlers, gid):
    return handlers["workspace.get_graph_summary"]({"graph_id": gid})["revision"]


def test_reversed_incoming_connection_preserves_fanout(scene, monkeypatch):
    _, handlers, graph, gid = scene
    src = graph.newNode("sbs::compositing::uniform")
    dst, other = [graph.newNode("sbs::compositing::output") for _ in range(2)]
    out, pin = "unique_filter_output", "inputNodeOutput"
    src.newPropertyConnectionFromId(out, other, pin)
    before = revision(handlers, gid)
    conn = src.newPropertyConnectionFromId(out, dst, pin)
    reverse = FakeConnection(
        dst, conn.getInputProperty(), src, conn.getOutputProperty()
    )
    original = dst.getPropertyConnections
    monkeypatch.setattr(
        dst, "getPropertyConnections", lambda p: [reverse] if original(p) else []
    )
    monkeypatch.setattr(
        reverse, "disconnect", lambda: pytest.fail("Reversed wrapper cannot disconnect")
    )
    edge = dict(
        from_node=src.getIdentifier(),
        from_pin=out,
        to_node=dst.getIdentifier(),
        to_pin=pin,
    )
    result = handlers["graph.disconnect_nodes"](
        {
            "graph_id": gid,
            "expected_revision": revision(handlers, gid),
            "connections": [edge],
        }
    )
    assert result["revision"] == before
    assert len(src.getPropertyConnections(conn.getOutputProperty())) == 1


def test_parent_size_is_in_pixels(scene):
    from sd_mcp_bridge.sd_env import parent_size

    graph = scene[2]
    assert parent_size(graph) == (1024, 1024)
    graph.setDefaultParentSize(FakeInt2(8, 16))
    assert parent_size(graph) == (8, 16)


def test_real_array_api_is_indexed_not_iterable(scene):
    class SDValueArray:
        def getSize(self):
            return 2

        def getItem(self, index):
            return FakeSDValue(index)

    assert SDValueCodec(scene[0]).sd_value_to_json(SDValueArray()) == [0, 1]


def test_same_graph_uid_in_distinct_packages_and_reopen(tmp_path):
    env = FakeSDEnv(allowed_roots=[tmp_path])
    handles = HandleRegistry(env)
    mgr = env.get_package_mgr()
    first, second = mgr.newUserPackage(), mgr.newUserPackage()
    a, b = env.new_comp_graph(first), env.new_comp_graph(second)
    b._uid = a._uid
    gid_a = handles.get_graph_id(a)
    assert handles.resolve_graph(handles.get_graph_id(b))[1] is b
    mgr.unloadUserPackage(first)
    handles.invalidate_closed()
    reopened = mgr.newUserPackage()
    reopened._uid = first._uid
    env.new_comp_graph(reopened)._uid = a._uid
    with pytest.raises(BridgeRPCError, match="not found"):
        handles.resolve_graph(gid_a)


@pytest.mark.parametrize("cycle", [False, True])
def test_reject_invalid_connection_batch_before_edit(scene, cycle):
    _, handlers, graph, gid = scene
    a, b = [graph.newNode("sbs::compositing::levels").getIdentifier() for _ in range(2)]
    before = revision(handlers, gid)
    edge = {"from_node": a, "to_node": b, "to_pin": "input1"}
    other = dict(edge, from_node=b, to_node=a) if cycle else edge
    with pytest.raises(BridgeRPCError) as err:
        handlers["graph.connect_nodes"](
            {"graph_id": gid, "expected_revision": before, "connections": [edge, other]}
        )
    assert err.value.code == ErrorCode.INVALID_PARAMS
    assert revision(handlers, gid) == before


def test_parameter_failure_restores_inside_same_history_group(scene, monkeypatch):
    env, handlers, graph, gid = scene
    node = graph.newNode("sbs::compositing::uniform")
    before = revision(handlers, gid)
    observed = []

    @contextmanager
    def group(label):
        try:
            yield
        finally:
            observed.append(revision(handlers, gid))

    monkeypatch.setattr(env, "undo_group", group)
    with pytest.raises(BridgeRPCError) as err:
        handlers["graph.set_node_parameters"](
            {
                "graph_id": gid,
                "expected_revision": before,
                "updates": [
                    {
                        "node_id": node.getIdentifier(),
                        "params": {"colorswitch": False, "missing": 2},
                    }
                ],
            }
        )
    assert err.value.data["rolled_back"] is True
    assert observed == [before]


def test_failed_compensation_reports_partial(scene, monkeypatch):
    _, handlers, graph, gid = scene
    monkeypatch.setattr(graph, "deleteNode", lambda node: None)
    with pytest.raises(BridgeRPCError) as err:
        handlers["graph.create_node"](
            {
                "graph_id": gid,
                "type_uri": "sbs::compositing::uniform",
                "expected_revision": revision(handlers, gid),
                "params": {"invalid": 1},
            }
        )
    assert err.value.code == ErrorCode.RECOVERY_INCOMPLETE
    assert err.value.data["rolled_back"] is False
    with pytest.raises(BridgeRPCError) as paused:
        handlers["graph.create_node"](
            {"graph_id": gid, "type_uri": "sbs::compositing::uniform"}
        )
    assert paused.value.code == ErrorCode.RECOVERY_INCOMPLETE
    state = handlers["workspace.get_graph_summary"]({"graph_id": gid})
    assert state["warnings"] and len(state["nodes"]) == 1
    handlers["graph.create_node"](
        {
            "graph_id": gid,
            "type_uri": "sbs::compositing::uniform",
            "expected_revision": state["revision"],
        }
    )


def test_summary_reuses_revision_and_detects_parent_change(scene, monkeypatch):
    _, handlers, graph, gid = scene
    node = graph.newNode("sbs::compositing::levels")
    original = node.getPropertyConnections
    calls = []

    def count(prop):
        calls.append(prop.getId())
        return original(prop)

    monkeypatch.setattr(node, "getPropertyConnections", count)
    summary = handlers["workspace.get_graph_summary"](
        {"graph_id": gid, "include_selection": True}
    )
    assert calls == ["input1"]
    assert summary["selection"]["revision"] == summary["revision"]
    graph.setDefaultParentSize(FakeInt2(512, 1024))
    assert revision(handlers, gid) != summary["revision"]


def test_preview_uses_texture_before_unloading_copy(scene, monkeypatch):
    env, handlers, graph, gid = scene
    graph.only_compute_connected_to_output = True
    node = graph.newNode("sbs::compositing::uniform")
    mgr = env.get_package_mgr()
    save = FakeTexture.save

    def save_while_alive(texture, path):
        assert len(mgr.getUserPackages()) == 2
        save(texture, path)

    monkeypatch.setattr(FakeTexture, "save", save_while_alive)
    result = handlers["preview.export_node_texture"](
        {"graph_id": gid, "node_id": node.getIdentifier()}
    )
    assert result["evaluation_mode"] == "isolated_copy_probe_output"
    assert mgr.getUserPackages() == [graph.getPackage()]


def test_never_probe_or_unload_original_if_host_returns_alias(scene, monkeypatch):
    env, handlers, graph, gid = scene
    graph.only_compute_connected_to_output = True
    node = graph.newNode("sbs::compositing::uniform")
    mgr = env.get_package_mgr()
    monkeypatch.setattr(mgr, "loadUserPackage", lambda *args: graph.getPackage())
    with pytest.raises(BridgeRPCError) as err:
        handlers["preview.export_node_texture"](
            {"graph_id": gid, "node_id": node.getIdentifier()}
        )
    assert err.value.code == ErrorCode.PREVIEW_UNAVAILABLE
    assert graph.getNodes() == [node]
    assert mgr.getUserPackages() == [graph.getPackage()]


def test_16bit_preview_stats_and_cleanup_scope(tmp_path):
    directory = tmp_path / "tmp/test/prev_0123456789abcdef"
    directory.mkdir(parents=True)
    other = directory / "keep.txt"
    other.write_text("keep")
    Image.new("I;16", (64, 64), 32768).save(directory / "preview.png")
    old_limit = Image.MAX_IMAGE_PIXELS
    _, meta = load_preview_image_and_stats(
        state_dir=tmp_path,
        instance_id="test",
        relative_path=directory.name + "/preview.png",
    )
    assert meta["stats"]["channels"]["L"]["mean"] == pytest.approx(0.5, abs=0.0001)
    assert Image.MAX_IMAGE_PIXELS == old_limit
    assert other.exists() and not (directory / "preview.png").exists()


def test_save_requires_overwrite_consent_and_sbs_extension(scene, tmp_path):
    _, handlers, _, _ = scene
    package = handlers["workspace.list_packages"]({})["packages"][0]
    args = {
        "package_id": package["package_id"],
        "expected_revision": package["revision"],
    }
    save = handlers["workspace.save_package"]
    with pytest.raises(BridgeRPCError):
        save(dict(args, mode="save_as", file_path=str(tmp_path / "bad.txt")))
    path = tmp_path / "test.sbs"
    saved = save(dict(args, mode="save_as", file_path=str(path)))
    args["expected_revision"] = saved["revision"]
    path.write_text("outside edit")
    with pytest.raises(BridgeRPCError):
        save(args)
    assert path.read_text() == "outside edit"
    save(dict(args, allow_overwrite=True))
    assert path.read_text() != "outside edit"


def test_install_refuses_source_or_unrelated_directory(tmp_path):
    with pytest.raises(ValueError):
        install_plugin._checked_destination(install_plugin.PLUGIN_PARENT)
    unrelated = tmp_path / "sd_mcp_bridge"
    unrelated.mkdir()
    with pytest.raises(ValueError):
        install_plugin.uninstall(tmp_path)
    assert unrelated.exists()


@pytest.mark.parametrize("wire", [protocol, client_protocol])
@pytest.mark.parametrize("number", ["NaN", "1e9999"])
def test_nonfinite_frames(wire, number):
    raw = ('{"x":' + number + "}").encode()
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(struct.pack(">I", len(raw)) + raw)
        with pytest.raises(wire.FramingError):
            wire.recv_frame(reader)


def test_operation_capacity_preserves_inflight():
    ops = OperationStore("test", max_records=1)
    ops.register_or_get("client", "op1", "write", {})
    with pytest.raises(BridgeRPCError) as err:
        ops.register_or_get("client", "op2", "write", {})
    assert err.value.code == ErrorCode.BUSY
    assert ops.get_status("client", "op1")["status"] == "queued"


def test_rejected_dispatch_never_stays_queued(tmp_path):
    dispatcher = MainThreadDispatcher({}, use_qt=False, max_pending=0)
    store = OperationStore("test")
    server = PluginRPCServer(
        dispatcher, instance_id="test", auth_token="secret", operation_store=store
    )
    try:
        result = server._process_authenticated_request(
            1, "graph.create_node", {"operation_id": "op"}, "client"
        )
        assert result["error"]["code"] == ErrorCode.BUSY
        assert store.get_status("client", "op")["status"] == "failed"
    finally:
        dispatcher.shutdown()


def test_status_does_not_wait_for_write_and_replay_is_idempotent(tmp_path):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(params):
        calls.append(params)
        entered.set()
        assert release.wait(5)
        return {"done": True}

    dispatcher = MainThreadDispatcher({"workspace.create_package": slow}, use_qt=False)
    server = PluginRPCServer(
        dispatcher,
        instance_id="test",
        auth_token="secret",
        operation_store=OperationStore("test"),
        registry=InstanceRegistry(tmp_path),
        port=0,
    )
    client = BridgeClientManager(ServerConfig(state_dir=tmp_path))
    server.start()
    args = {"operation_id": "slow"}
    try:
        with ThreadPoolExecutor(2) as pool:
            write = pool.submit(
                client.call, "workspace.create_package", args, instance_id="test"
            )
            try:
                assert entered.wait(2)
                status = pool.submit(
                    client.call, "operation.status", args, instance_id="test"
                )
                assert status.result(timeout=2)["status"] == "running"
            finally:
                release.set()
            assert write.result(timeout=2)["operation_id"] == "slow"
            assert client.call("workspace.create_package", args)["done"]
            assert len(calls) == 1
    finally:
        client.close_all()
        server.stop()
        dispatcher.shutdown()


@pytest.mark.parametrize("method", ["graph.compute", "preview.export_node_texture"])
def test_absolute_size_budget_applies_before_compute(scene, monkeypatch, method):
    _, handlers, graph, gid = scene
    node = graph.newNode("sbs::compositing::uniform")
    handlers["graph.set_node_parameters"](
        {
            "graph_id": gid,
            "expected_revision": revision(handlers, gid),
            "updates": [
                {
                    "node_id": node.getIdentifier(),
                    "params": {
                        "$outputsize": {"mode": "absolute", "value": [4096, 4096]}
                    },
                }
            ],
        }
    )
    monkeypatch.setattr(graph, "compute", lambda: pytest.fail("Over-budget compute"))
    with pytest.raises(BridgeRPCError) as err:
        handlers[method]({"graph_id": gid, "node_id": node.getIdentifier()})
    assert err.value.code == ErrorCode.COMPUTE_FAILED


def test_multi_registry_updates_are_serialized(tmp_path):
    registries = [InstanceRegistry(tmp_path) for _ in range(4)]
    barrier = threading.Barrier(len(registries))

    def register(i):
        barrier.wait(timeout=3)
        registries[i].register(
            instance_id=f"designer_{i}",
            host="127.0.0.1",
            port=9877 + i,
            auth_token="private",
            designer_version="test",
            qt_binding="test",
        )

    with ThreadPoolExecutor(len(registries)) as pool:
        list(pool.map(register, range(len(registries))))
    assert len(registries[0].list_entries()) == len(registries)
    assert "private" not in registries[0].instances_file.read_text()


def test_shutdown_cancels_queued_request_without_waiting_for_handler():
    entered, release, posted = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def slow(params):
        entered.set()
        release.wait(5)
        return {}

    dispatcher = MainThreadDispatcher(
        {"slow": slow, "queued": calls.append}, use_qt=False
    )
    original_put = dispatcher._queue.put

    def post(ticket):
        original_put(ticket)
        if ticket is not None and ticket.method == "queued":
            posted.set()

    dispatcher._queue.put = post
    with ThreadPoolExecutor(2) as pool:
        try:
            running = pool.submit(dispatcher.invoke_sync, "slow", {})
            assert entered.wait(2)
            queued = pool.submit(dispatcher.invoke_sync, "queued", {})
            assert posted.wait(2)
            dispatcher.shutdown(wait_timeout=0)
            with pytest.raises(BridgeRPCError) as err:
                queued.result(timeout=1)
            assert err.value.code == ErrorCode.BUSY
        finally:
            release.set()
            dispatcher.shutdown()
        assert running.result(timeout=1) == {}
        assert not calls


@pytest.mark.parametrize("mode", ["auto", "physical_sky"])
def test_material_failure_discards_clone_and_library_resources(
    scene, monkeypatch, mode
):
    from sd_mcp_bridge.handlers import material

    env, handlers, graph, gid = scene
    original = graph.newNode("sbs::compositing::uniform")
    mgr = env.get_package_mgr()
    released = []

    def resolve(env, uri, *, cleanup):
        cleanup.callback(released.append, uri)
        return uri

    def fail(
        handler, target, links, values, light_uri, lighting, size, path, resources
    ):
        assert target is not graph and target.getPackage() is not graph.getPackage()
        target.newNode("sbs::compositing::uniform")
        raise RuntimeError("test render failure")

    monkeypatch.setattr(material, "sources", lambda *_: {"basecolor": ("1", "output")})
    monkeypatch.setattr(material, "_resolve_library_resource", resolve)
    monkeypatch.setattr(material, "evaluate", fail)
    with pytest.raises(BridgeRPCError, match="test render failure"):
        handlers["preview.render_material"](
            {"graph_id": gid, "size": 256, "lighting": mode}
        )
    assert mgr.getUserPackages() == [graph.getPackage()]
    assert graph.getNodes() == [original]
    assert released == [
        material.STUDIO_URI if mode == "auto" else material.SKY_URI,
        material.RENDER_URI,
    ]


def test_lookdev_cache(scene, monkeypatch, tmp_path):
    from sd_mcp_bridge.handlers import material

    env, handlers, graph, gid = scene
    graph.newNode("sbs::compositing::uniform")
    assert (
        handlers["workspace.get_graph_summary"]({"graph_id": gid, "lookdev": True})[
            "lookdev"
        ]["passes"]
        == material.PASSES
    )
    monkeypatch.setattr(material, "sources", lambda *_: {"basecolor": ("1", "pin")})
    monkeypatch.setattr(
        material, "_resolve_library_resource", lambda *a, **kw: object()
    )
    monkeypatch.setattr(material, "_find_output_property", lambda *a: None)
    monkeypatch.setattr(material, "_extract_sd_texture", lambda *a: None)
    data = [b"texture"]
    monkeypatch.setattr(
        material, "copy_texture_pixels_to_npy_bytes", lambda *a: (data[0], {})
    )
    calls = []

    def evaluate(*args):
        paths = args[-2]
        calls.append(list(paths))
        for path in paths.values():
            Image.new("RGB", (256, 256)).save(path)

    monkeypatch.setattr(material, "evaluate", evaluate)
    monkeypatch.setattr(material, "_CACHE", material.OrderedDict())

    def render(**kw):
        info = handlers["preview.render_material"](
            dict(graph_id=gid, size=256, cache=True, **kw)
        )
        for rel in info["pass_paths"].values():
            path = tmp_path / "tmp" / "test" / rel
            assert path.exists()
            path.unlink()
            path.parent.rmdir()
        return info["cache"]

    assert render(passes=list(material.PASSES)) == "miss"
    assert render(passes=["output"]) == "hit"
    data[0] = b"changed"
    assert render(passes=["output"]) == "miss"
    assert render(passes=["output"], exposure=1) == "miss"
    assert len(calls) == 3
