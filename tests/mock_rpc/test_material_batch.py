"""Review frames, source maps and error cleanup via a shared private package."""

from collections import OrderedDict

import pytest
from PIL import Image
from sd_mcp_bridge.handlers import build_handler_registry, material
from sd_mcp_bridge.protocol import BridgeRPCError
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server

from tests.fakes import FakeCompGraph, FakeSDEnv, FakeSDValue


@pytest.fixture
def scene(tmp_path, monkeypatch):
    env = FakeSDEnv(allowed_roots=[tmp_path])
    handlers = build_handler_registry(instance_id="test", env=env, state_dir=tmp_path)
    gid = handlers["workspace.create_package"]({"graph_name": "fixture"})["graph_id"]
    graph = env.ui_mgr.active_graph
    paint = graph.newNode("sbs::compositing::uniform")
    output = graph.newNode("sbs::compositing::output")
    output.setAnnotationPropertyValueFromId("identifier", FakeSDValue("basecolor"))
    paint.newPropertyConnectionFromId("unique_filter_output", output, "inputNodeOutput")
    stats = {"clones": 0, "computes": 0, "fingerprints": 0, "renders": 0}
    mgr = env.get_package_mgr()
    original_copy = mgr.saveCopyOfPackageAs
    original_compute = FakeCompGraph.compute

    def copy(package, path):
        stats["clones"] += 1
        return original_copy(package, path)

    def compute(target):
        assert target is not graph
        stats["computes"] += 1
        return original_compute(target)

    def fingerprint(*args):
        stats["fingerprints"] += 1
        return stats.get("key", b"snapshot")

    def bind(handler, target, links, values, *args):
        assert target is not graph
        assert "basecolor" in links
        return values

    def save(handler, node, size, paths):
        stats["renders"] += 1
        if stats.get("fail") and stats["renders"] == 2:
            raise RuntimeError("injected render failure")
        for key, path in paths.items():
            Image.new("RGB", (size, size), "white" if key == "uv" else "green").save(
                path
            )

    monkeypatch.setattr(mgr, "saveCopyOfPackageAs", copy)
    monkeypatch.setattr(FakeCompGraph, "compute", compute)
    monkeypatch.setattr(env, "get_default_resources_dir", lambda: tmp_path)
    monkeypatch.setattr(
        material, "_resolve_library_resource", lambda *a, **kw: object()
    )
    monkeypatch.setattr(material, "procedural_key", fingerprint)
    monkeypatch.setattr(material, "bind_render", bind)
    monkeypatch.setattr(material, "save_passes", save)
    monkeypatch.setattr(material, "_CACHE", OrderedDict())
    original_nodes = graph.getNodes()
    yield handlers, gid, stats
    assert mgr.getUserPackages() == [graph.getPackage()]
    assert graph.getNodes() == original_nodes
    assert not list((tmp_path / "tmp" / "test").glob("prev_*"))


@pytest.mark.asyncio
async def test_overview_shared_graph_and_quick_quality(scene, tmp_path, monkeypatch):
    handlers, gid, stats = scene
    server, client = create_server(
        ServerConfig(state_dir=tmp_path, toolsets={"vision"})
    )
    calls = []

    def call(method, params, **kwargs):
        calls.append(method)
        info = handlers[method](params)
        if stats.get("stale") and method == "preview.render_material_batch":
            info["views"][0]["revision"] = "stale"
        if stats.get("reorder") and method == "preview.render_material_batch":
            info["views"].reverse()
        return info

    monkeypatch.setattr(client, "call", call)

    async def review(**kwargs):
        return await server.call_tool(
            "sd_review_material", dict(graph_id=gid, **kwargs)
        )

    try:
        result = await review()
        assert not result.is_error, result.content[-1].text
        assert calls == ["workspace.get_graph_summary", "preview.render_material_batch"]
        assert stats == {"clones": 1, "computes": 1, "renders": 5, "fingerprints": 1}
        info = result.structured_content
        assert info["native_supersampling"] == 4
        assert info["batched_views"] == [
            "front",
            "grazing",
            "closeup",
            "tiling",
            "sphere",
        ]
        assert info["renders"]["cube"]["backend"] == "approximate"
        assert info["renders"]["front"]["mask_source"] == "native_uv"
        assert info["display_seam_checks"] == ["basecolor"]
        assert not (await review()).is_error
        assert stats["renders"] == 5
        assert stats["computes"] == 1
        assert (await review(page="quick")).structured_content[
            "native_supersampling"
        ] == 2
        assert stats["renders"] == 8
        assert stats["computes"] == 2
        assert (await review(page="quick", quality="final")).structured_content[
            "native_supersampling"
        ] == 4
        assert stats["renders"] == 8
        assert stats["computes"] == 2
        assert (await review(page="quick", supersampling=1)).structured_content[
            "native_supersampling"
        ] == 1
        stats["key"] = b"dependency changed"
        result = await review(page="quick")
        assert result.structured_content["renders"]["front"]["cache"] == "miss"
        before = stats.copy()
        result = await review(page="quick", cache=False)
        assert result.structured_content["renders"]["front"]["cache"] == "bypass"
        assert stats["fingerprints"] == before["fingerprints"]
        assert stats["computes"] == before["computes"] + 1
        stats["reorder"] = True
        result = await review(page="quick")
        assert result.is_error and "Incomplete batch" in result.content[0].text
        stats["stale"] = True
        result = await review(page="quick")
        assert result.is_error and "STALE_TARGET" in result.content[0].text
    finally:
        client.close_all()


def test_failure_never_publishes_partial_frames(scene):
    handlers, gid, stats = scene
    rev = handlers["workspace.get_graph_summary"]({"graph_id": gid})["revision"]
    render = handlers["preview.render_material_batch"]
    views = [{"preset": "front"}, {"preset": "grazing"}]
    params = {
        "graph_id": gid,
        "expected_revision": rev,
        "views": views,
        "size": 256,
        "cache": True,
    }
    for extra in [
        {"expected_revision": "wrong"},
        {"size": 2048},
        {"views": views * 4},
        {"maps": ["secret"]},
        {"views": [{"preset": "front", "size": 4096}, views[1]]},
    ]:
        with pytest.raises(BridgeRPCError):
            render({**params, **extra})
    assert stats["clones"] == 0
    stats["fail"] = True
    with pytest.raises(BridgeRPCError, match="injected render failure"):
        render(params)
    assert not material._CACHE
