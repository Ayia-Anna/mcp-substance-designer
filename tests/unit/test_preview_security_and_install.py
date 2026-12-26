from __future__ import annotations

import json
try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path

import pytest
from PIL import Image

from sd_mcp_server.protocol import BridgeRPCError, ErrorCode
from sd_mcp_server.vision.preview import load_preview_image_and_stats

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_preview_rejects_path_traversal(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    inst_tmp = state_dir / "tmp" / "inst_1"
    inst_tmp.mkdir(parents=True)
    secret = state_dir / "secret.png"
    Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(secret)

    with pytest.raises(BridgeRPCError) as exc:
        load_preview_image_and_stats(
            state_dir=state_dir,
            instance_id="inst_1",
            relative_path="../../secret.png",
        )
    assert exc.value.code == ErrorCode.PERMISSION_DENIED
    assert secret.exists()


def test_install_plugin_copy_and_uninstall(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "install_plugin", REPO_ROOT / "scripts" / "install_plugin.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    dest = mod.install(tmp_path, mode="copy", force=False)
    assert (dest / "pluginInfo.json").exists()
    assert (dest / "sd_mcp_bridge" / "__init__.py").exists()

    # Refuses overwrite without --force
    with pytest.raises(FileExistsError):
        mod.install(tmp_path, mode="copy", force=False)

    # Succeeds with --force
    mod.install(tmp_path, mode="copy", force=True)
    assert dest.exists()

    # Uninstall removes it cleanly
    mod.uninstall(tmp_path)
    assert not dest.exists()


def test_client_example_configs_are_valid() -> None:
    codex_cfg = tomllib.loads(
        (REPO_ROOT / "integrations" / "codex" / "config.example.toml").read_text(encoding="utf-8")
    )
    srv = codex_cfg["mcp_servers"]["substance_designer"]
    assert srv["args"][:2] == ["--transport", "stdio"]
    assert set(srv["enabled_tools"]) == {
        "sd_list_instances", "sd_get_status", "sd_get_operation_status", "sd_get_selection",
        "sd_list_packages", "sd_get_graph_summary", "sd_list_recipes", "sd_get_recipe",
        "sd_search_knowledge", "sd_get_material_guide", "sd_plan_material",
    }

    agy_cfg = json.loads(
        (REPO_ROOT / "integrations" / "antigravity" / "mcp_config.example.json").read_text(
            encoding="utf-8"
        )
    )
    agy_srv = agy_cfg["mcpServers"]["substance_designer"]
    assert agy_srv["enabledTools"] == srv["enabled_tools"]
    assert agy_srv["timeoutSeconds"] == srv["tool_timeout_sec"] == 360
