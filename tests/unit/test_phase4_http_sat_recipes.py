from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from sd_mcp_server.catalog import NodeCatalog
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.dsl import compile_batch_plan
from sd_mcp_server.http_transport import (
    build_streamable_http_app,
    is_origin_allowed,
)
from sd_mcp_server.protocol import BridgeRPCError
from sd_mcp_server.recipes import get_recipe, list_recipe_categories, list_recipes
from sd_mcp_server.sat import SATBackend
from sd_mcp_server.server import create_server

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_DESIGNER_PACKAGES = Path(os.environ["SD_MCP_TEST_PACKAGES"]) if os.getenv("SD_MCP_TEST_PACKAGES") else None


def _parse_text(res: Any) -> dict[str, Any]:
    content = res.content if hasattr(res, "content") else res[0]
    texts = [c for c in content if getattr(c, "type", None) == "text"]
    assert texts
    return json.loads(texts[-1].text)


# ---------------------------------------------------------------------------
# 1. Streamable HTTP Transport Security & E2E Tests
# ---------------------------------------------------------------------------


def test_origin_validation_rules() -> None:
    assert is_origin_allowed("http://127.0.0.1:8765")
    assert is_origin_allowed("http://localhost:3000")
    assert is_origin_allowed("https://localhost")
    assert is_origin_allowed("http://[::1]:8765")

    assert not is_origin_allowed("")
    assert not is_origin_allowed("null")
    assert not is_origin_allowed("https://evil.example")
    assert not is_origin_allowed("http://127.0.0.1.evil.example")
    assert not is_origin_allowed("http://evil.com@127.0.0.1:8765")
    assert not is_origin_allowed("http://127.0.0.1:8765/path")
    assert not is_origin_allowed("file:///C:/Windows")

    # Explicit allowlist restricts to listed origins only
    allow = {"https://trusted.local:9443"}
    assert is_origin_allowed("https://trusted.local:9443", allow)
    assert not is_origin_allowed("http://127.0.0.1:8765", allow)
    assert not is_origin_allowed("https://evil.example", allow)


@pytest.mark.asyncio
async def test_streamable_http_rejects_non_loopback_short_token_and_disables_developer_tools(
    tmp_path: Path,
) -> None:
    cfg = ServerConfig(
        state_dir=tmp_path / "state",
        transport="streamable-http",
        enable_developer_tools=True,  # MUST be ignored over HTTP!
    )
    mcp, client = create_server(cfg)
    try:
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert "sd_execute_python" not in names
        assert len(names) == 51
        assert {"sd_search_knowledge", "sd_get_material_guide", "sd_plan_material"} <= names

        # Non-loopback host rejected
        with pytest.raises(ValueError, match="loopback"):
            build_streamable_http_app(
                mcp,
                bearer_token="a" * 32,
                http_host="0.0.0.0",
            )

        # Short bearer token rejected
        with pytest.raises(ValueError, match="at least"):
            build_streamable_http_app(
                mcp,
                bearer_token="too-short",
                http_host="127.0.0.1",
            )
    finally:
        client.close_all()


async def _asgi_post(
    app: Any,
    path: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> tuple[int, dict[str, str], bytes]:
    body_bytes = json.dumps(payload).encode("utf-8")
    raw_headers = [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in headers.items()]
    raw_headers.append((b"host", b"127.0.0.1:8765"))
    raw_headers.append((b"content-length", str(len(body_bytes)).encode("latin1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin1"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8765),
    }
    sent_body = False
    done_event = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await done_event.wait()
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin1").lower()] = v.decode("latin1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                done_event.set()

    await app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


@pytest.mark.asyncio
async def test_streamable_http_auth_origin_and_mcp_initialize(tmp_path: Path) -> None:
    token = "sd_mcp_test_bearer_token_0123456789abcdef"
    cfg = ServerConfig(
        state_dir=tmp_path / "state",
        transport="streamable-http",
        enable_developer_tools=True,
    )
    mcp, client = create_server(cfg)
    app = build_streamable_http_app(
        mcp,
        bearer_token=token,
        http_host="127.0.0.1",
        streamable_http_path="/mcp",
        stateless_http=True,
    )

    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "http-test", "version": "0.4.0"},
        },
    }
    base_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    try:
        async with mcp.session_manager.run():
            # 1. Missing bearer token -> 401
            status, _, _ = await _asgi_post(app, "/mcp", init_payload, base_headers)
            assert status == 401

            # 2. Wrong bearer token -> 401
            status, _, _ = await _asgi_post(
                app,
                "/mcp",
                init_payload,
                {**base_headers, "Authorization": "Bearer wrong_token_0000000000"},
            )
            assert status == 401

            # 3. Disallowed Origin -> 403 (even with valid Bearer token!)
            status, _, _ = await _asgi_post(
                app,
                "/mcp",
                init_payload,
                {
                    **base_headers,
                    "Authorization": f"Bearer {token}",
                    "Origin": "https://evil.example",
                },
            )
            assert status == 403

            # 4. Valid Bearer + valid loopback Origin -> 200 MCP initialize succeeds
            status, _, body = await _asgi_post(
                app,
                "/mcp",
                init_payload,
                {
                    **base_headers,
                    "Authorization": f"Bearer {token}",
                    "Origin": "http://127.0.0.1:8765",
                },
            )
            assert status == 200
            assert b"substance_designer" in body
    finally:
        client.close_all()


# ---------------------------------------------------------------------------
# 2. SAT Headless Backend Tests (shell=False, path guard, cook & render)
# ---------------------------------------------------------------------------


def test_sat_backend_cook_render_and_security_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    fake_sat_dir = tmp_path / "sat_bin"
    fake_sat_dir.mkdir()
    cooker_bin = fake_sat_dir / ("sbscooker.exe" if sys.platform == "win32" else "sbscooker")
    renderer_bin = fake_sat_dir / ("sbsrender.exe" if sys.platform == "win32" else "sbsrender")
    cooker_bin.write_text("stub", encoding="utf-8")
    renderer_bin.write_text("stub", encoding="utf-8")

    sbs_file = root / "brick.sbs"
    sbs_file.write_text("<package/>", encoding="utf-8")
    outside_sbs = outside / "secret.sbs"
    outside_sbs.write_text("<package/>", encoding="utf-8")

    backend = SATBackend(allowed_roots=[root], sat_dir=fake_sat_dir)
    probe = backend.probe()
    assert probe["available"] is True
    assert probe["sbscooker"] == str(cooker_bin.resolve())
    assert probe["sbsrender"] == str(renderer_bin.resolve())

    # Workspace boundary check rejects outside path
    with pytest.raises(BridgeRPCError) as exc_info:
        backend.cook_sbs_to_sbsar(sbs_path=str(outside_sbs), output_dir=str(root / "out"))
    assert exc_info.value.error_type == "PERMISSION_DENIED"

    captured_calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_calls.append((cmd, kwargs))
        assert kwargs.get("shell") is False
        exe = Path(cmd[0]).stem.lower()
        if exe == "sbscooker":
            out_dir = Path(cmd[cmd.index("--output-path") + 1])
            out_name = cmd[cmd.index("--output-name") + 1]
            (out_dir / f"{out_name}.sbsar").write_bytes(b"FAKE_SBSAR_DATA")
        elif exe == "sbsrender":
            out_dir = Path(cmd[cmd.index("--output-path") + 1])
            fmt = cmd[cmd.index("--output-format") + 1]
            (out_dir / f"basecolor.{fmt}").write_bytes(b"PNG_STUB")
            (out_dir / f"normal.{fmt}").write_bytes(b"PNG_STUB")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Cook .sbs -> .sbsar
    cooked = backend.cook_sbs_to_sbsar(
        sbs_path=str(sbs_file),
        output_dir=str(root / "cooked"),
        output_name="brick_v1",
    )
    assert Path(cooked["output_sbsar"]).is_file()
    assert cooked["bytes"] == len(b"FAKE_SBSAR_DATA")

    # Overwrite refused when allow_overwrite=False
    with pytest.raises(BridgeRPCError) as exc_ow:
        backend.cook_sbs_to_sbsar(
            sbs_path=str(sbs_file),
            output_dir=str(root / "cooked"),
            output_name="brick_v1",
            allow_overwrite=False,
        )
    assert exc_ow.value.error_type == "PERMISSION_DENIED"

    # Render 2 variants via sbsrender
    rendered = backend.render_sbsar_variants(
        sbsar_path=cooked["output_sbsar"],
        output_dir=str(root / "renders"),
        format="png",
        output_size_log2=9,
        variants=[
            {"name": "seed_1", "randomseed": 1, "params": {"roughness_scale": 0.4}},
            {"name": "seed_2", "randomseed": 2, "params": {"tint": [0.8, 0.2, 0.1]}},
        ],
    )
    assert rendered["resolution"] == 512
    assert len(rendered["variants"]) == 2
    assert len(rendered["variants"][0]["files"]) == 2
    # Confirm CLI arguments passed safely without shell interpolation
    render_cmd = captured_calls[-1][0]
    assert "$outputsize@9,9" in render_cmd
    assert "$randomseed@2" in render_cmd
    assert "tint@0.8,0.2,0.1" in render_cmd

    # Bad parameter name rejected
    with pytest.raises(BridgeRPCError) as exc_bad:
        backend.render_sbsar_variants(
            sbsar_path=cooked["output_sbsar"],
            output_dir=str(root / "renders_bad"),
            variants=[{"name": "bad", "params": {"foo; rm -rf /": 1}}],
        )
    assert exc_bad.value.error_type == "INVALID_PARAMS"


@pytest.mark.asyncio
async def test_sd_sat_batch_render_tool_probe_works_offline(tmp_path: Path) -> None:
    cfg = ServerConfig(state_dir=tmp_path / "state", allowed_roots=[tmp_path])
    mcp, client = create_server(cfg)
    try:
        res = await mcp.call_tool("sd_sat_batch_render", {"action": "probe"})
        assert not res.is_error
        data = _parse_text(res)
        assert data["backend"] == "sat_headless"
        assert "available" in data
    finally:
        client.close_all()


# ---------------------------------------------------------------------------
# 3. Procedural Material Recipes & DSL Compiler Verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_material_recipes_list_get_and_compile_cleanly(tmp_path: Path) -> None:
    all_recipes = list_recipes()
    assert len(all_recipes) >= 40
    categories = list_recipe_categories()
    assert set(categories) >= {
        "stylized", "industrial", "finishes", "effects", "organic",
        "fabric",
        "masonry",
        "metal",
        "pbr_utility",
        "terrain",
        "wall",
        "wood",
    }
    ids = {r["id"] for r in all_recipes}
    assert {
        "pbr_height_to_maps",
        "pbr_height_to_ao_curvature",
        "surface_dirt_cavity_mask",
        "brick_wall_height",
        "cobblestone_paving_height",
        "stone_wall_blocks_height",
        "wood_planks_height",
        "wood_bark_height",
        "metal_edge_wear_mask",
        "brushed_metal_anisotropy",
        "metal_rust_patina_mask",
        "fabric_weave_height",
        "fabric_heavy_canvas_height",
        "leather_grain_height",
        "terrain_erosion_height",
        "sand_dunes_ripples_height",
        "cracked_mud_ground_height",
        "plaster_stucco_wall_height",
        "poured_concrete_wall_height",
        "ceramic_wall_tiles_height",
    } <= ids

    assert sum(categories.values()) == len(ids)
    assert {r["id"] for r in list_recipes(query="风格化 发光")} >= {"lava_emissive_fissures"}
    assert list_recipes(query="金属磨损")[0]["id"] == "metal_edge_wear_mask"
    assert list_recipes(query="LOW poly")[0]["id"] == "facet_crystal_planes"
    # Filter by category, difficulty, and query
    masonry = list_recipes(category="masonry")
    assert len(masonry) == categories["masonry"]
    assert all(row["category"] == "masonry" for row in masonry)
    assert {"brick_wall_height", "stone_wall_blocks_height", "cobblestone_paving_height"} <= {
        row["id"] for row in masonry
    }
    assert len(list_recipes(category="wall")) == 3
    assert len(list_recipes(difficulty="advanced")) >= 1
    assert len(list_recipes(query="curvature")) >= 1
    assert len(list_recipes(query="concrete")) >= 1

    # Verify atomic recipe compiles with zero conflicts and zero unverified items even offline
    catalog = NodeCatalog(tmp_path / "cat_state")
    empty_summary = {"graph_id": "g_test", "revision": "rev_0", "nodes": [], "connections": []}

    atomic_rec = get_recipe("pbr_height_to_maps")
    assert atomic_rec is not None
    dsl = atomic_rec["batch_dsl"]
    plan = compile_batch_plan(
        nodes=dsl["nodes"],
        connections=dsl["connections"],
        graph_summary=empty_summary,
        catalog=catalog,
        frame=dsl.get("frame"),
        auto_layout=True,
    )
    assert plan["valid"] is True, plan["conflicts"]
    assert plan["unverified_items"] == []

    # Verify all library recipes compile with zero conflicts (and zero unverified items if Designer 15.1.3 is installed)
    if LOCAL_DESIGNER_PACKAGES is not None:
        catalog.refresh({"builtin": LOCAL_DESIGNER_PACKAGES}, designer_version="15.1.3")

    for summary in all_recipes:
        rec = get_recipe(summary["id"])
        assert rec is not None
        rdsl = rec["batch_dsl"]
        nodes_by_ref = {n["ref"]: n for n in rdsl["nodes"]}
        assert rec.get("aliases")
        assert rec["outputs"]
        for usage, endpoint in rec["outputs"].items():
            ref, pin = endpoint.split(".")
            assert rec["recommended_wiring"][usage + "_out"].startswith(endpoint + " -> ")
            assert ref in nodes_by_ref
            if LOCAL_DESIGNER_PACKAGES is not None:
                entry = catalog.get_entry(nodes_by_ref[ref]["type"])
                assert pin in {output["id"] for output in entry["outputs"]}
        assert rec.get("tunable_parameters"), f"Recipe {summary['id']} missing tunable_parameters"
        assert rec.get("recommended_wiring"), f"Recipe {summary['id']} missing recommended_wiring"
        for tp in rec["tunable_parameters"]:
            assert tp["node_ref"] in nodes_by_ref, f"{summary['id']} tunable_param references unknown ref {tp['node_ref']}"
            if LOCAL_DESIGNER_PACKAGES is not None:
                entry = catalog.get_entry(nodes_by_ref[tp["node_ref"]]["type"])
                assert entry is not None
                valid_params = {p["id"] for p in entry.get("inputs", []) if not p.get("connectable")}
                assert tp["param"] in valid_params, (
                    f"{summary['id']} tunable_param {tp['node_ref']}.{tp['param']} not in {sorted(valid_params)}"
                )

        rplan = compile_batch_plan(
            nodes=rdsl["nodes"],
            connections=rdsl["connections"],
            graph_summary=empty_summary,
            catalog=catalog,
            frame=rdsl.get("frame"),
            auto_layout=True,
        )
        assert rplan["valid"] is True, f"Recipe {summary['id']} failed compile: {rplan['conflicts']}"
        if LOCAL_DESIGNER_PACKAGES is not None:
            assert rplan["unverified_items"] == [], f"Recipe {summary['id']} has unverified items: {rplan['unverified_items']}"
            assert rplan["warnings"] == [], f"Recipe {summary['id']} has param warnings: {rplan['warnings']}"

    # Verify MCP tools sd_list_recipes / sd_get_recipe
    cfg = ServerConfig(state_dir=tmp_path / "state")
    mcp, client = create_server(cfg)
    try:
        matches = _parse_text(await mcp.call_tool("sd_list_recipes", {"query": "蜂窝"}))
        assert matches["recipes"][0]["id"] == "hex_energy_shield"
        listed = _parse_text(await mcp.call_tool("sd_list_recipes", {"category": "wood"}))
        assert listed["count"] == categories["wood"]
        assert {r["id"] for r in listed["recipes"]} == {
            r["id"] for r in all_recipes if r["category"] == "wood"
        }
        assert listed["categories"]["wall"] == 3

        wall_listed = _parse_text(await mcp.call_tool("sd_list_recipes", {"category": "wall"}))
        assert wall_listed["count"] == 3

        got = _parse_text(await mcp.call_tool("sd_get_recipe", {"recipe_id": "poured_concrete_wall_height"}))
        assert got["id"] == "poured_concrete_wall_height"
        assert got["license"] == "MIT"
        assert len(got["tunable_parameters"]) >= 3

        missing = await mcp.call_tool("sd_get_recipe", {"recipe_id": "does_not_exist"})
        assert missing.is_error
        assert _parse_text(missing)["error_type"] == "RECIPE_NOT_FOUND"
    finally:
        client.close_all()


# ---------------------------------------------------------------------------
# 4. MIT License, Antigravity Plugin Bundle, Knowledge Sync & Release Packager
# ---------------------------------------------------------------------------


def test_mit_license_plugin_bundle_sync_and_release_packager(tmp_path: Path) -> None:
    # 1. Root LICENSE is MIT with the upstream copyright holder
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "Copyright (c) 2026 Ayianna" in license_text
    assert "Permission is hereby granted, free of charge" in license_text

    # 2. Plugin manifests declare MIT + mcp-substance-designer and valid JSON
    sd_plugin_info = json.loads(
        (REPO_ROOT / "packages" / "sd-mcp-plugin" / "sd_mcp_bridge" / "pluginInfo.json").read_text(encoding="utf-8")
    )
    assert sd_plugin_info["license"] == "MIT"
    assert sd_plugin_info["author"] == "mcp-substance-designer"

    agy_dir = REPO_ROOT / "integrations" / "antigravity" / "plugin" / "substance-designer-mcp"
    agy_manifest = json.loads((agy_dir / "plugin.json").read_text(encoding="utf-8"))
    assert agy_manifest["name"] == "substance-designer-mcp"
    assert agy_manifest["license"] == "MIT"
    assert agy_manifest["author"] == "mcp-substance-designer"

    agy_mcp = json.loads((agy_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "substance_designer" in agy_mcp["mcpServers"]
    assert (agy_dir / "rules" / "AGENTS.md").is_file()
    assert (agy_dir / "skills" / "substance-designer" / "SKILL.md").is_file()

    # HTTP client config examples parse cleanly
    http_json = json.loads(
        (REPO_ROOT / "integrations" / "antigravity" / "mcp_config.http.example.json").read_text(encoding="utf-8")
    )
    assert http_json["mcpServers"]["substance_designer"]["url"] == "http://127.0.0.1:8765/mcp"

    # 3. Knowledge sync --check passes with zero drift
    sync_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "sync_knowledge.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sync_proc.returncode == 0, sync_proc.stdout + sync_proc.stderr

    # 4. Release packager creates valid .sdplugin and Antigravity plugin zips with LICENSE and no __pycache__
    rel_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "build_release.py"),
            "--plugins-only",
            "--out-dir",
            str(tmp_path / "dist"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel_proc.returncode == 0, rel_proc.stdout + rel_proc.stderr

    sdplugin_zips = list((tmp_path / "dist").glob("sd_mcp_bridge.sdplugin"))
    agy_zips = list((tmp_path / "dist").glob("antigravity-substance-designer-mcp-*.zip"))
    assert len(sdplugin_zips) == 1
    assert len(agy_zips) == 1
    assert not list((tmp_path / "dist").glob("*.whl"))

    with zipfile.ZipFile(sdplugin_zips[0], "r") as zf:
        names = set(zf.namelist())
        assert f"{sdplugin_zips[0].stem}/pluginInfo.json" in names
        assert "sd_mcp_bridge/LICENSE" in names
        assert "sd_mcp_bridge/sd_mcp_bridge/__init__.py" in names
        assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)

    with zipfile.ZipFile(agy_zips[0], "r") as zf:
        names = set(zf.namelist())
        assert "substance-designer-mcp/plugin.json" in names
        assert "substance-designer-mcp/mcp_config.json" in names
        assert "substance-designer-mcp/LICENSE" in names
        assert "substance-designer-mcp/rules/AGENTS.md" in names
        assert "substance-designer-mcp/skills/substance-designer/SKILL.md" in names

