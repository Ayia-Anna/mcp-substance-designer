#!/usr/bin/env python3
"""Build MIT-licensed distributable release archives for Substance Designer and Antigravity.

Outputs (under dist/ by default):
  - sd_mcp_bridge.sdplugin        (Adobe Substance 3D Designer plugin archive)
  - antigravity-substance-designer-mcp-<version>.zip  (Antigravity Plugin bundle)

Usage:
    uv run --no-sync python scripts/build_release.py
    uv run --no-sync python scripts/build_release.py --out-dir dist
"""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_SRC = REPO_ROOT / "packages" / "sd-mcp-plugin" / "sd_mcp_bridge"
AGY_PLUGIN_SRC = REPO_ROOT / "integrations" / "antigravity" / "plugin" / "substance-designer-mcp"
LICENSE_FILE = REPO_ROOT / "LICENSE"


def _version(manifest: Path) -> str:
    version = json.loads(manifest.read_text(encoding="utf-8"))["version"]
    if not re.fullmatch(r"[0-9]+(?:[.][0-9]+){2}(?:[-+][a-zA-Z0-9.-]+)?", version):
        raise ValueError(f"Invalid release version in {manifest}")
    return version


def _archive(target: Path, root: Path, files: list[str], prefix: str = "") -> Path:
    # Write only distribution files. Local settings, tokens and previous builds stay out.
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        staged = Path(temp) / target.name
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in sorted(files):
                source = root / name
                if source.resolve() != root.resolve() / name:
                    raise ValueError(f"Unexpected linked release file: {name}")
                zf.write(source, prefix + name)
            zf.write(LICENSE_FILE, prefix + "LICENSE")
        os.replace(staged, target)
    return target


def build_sdplugin(out_dir: Path) -> Path:
    _version(PLUGIN_SRC / "pluginInfo.json")
    files = ["pluginInfo.json", "sd_mcp_bridge/__init__.py"]
    files.extend(
        path.relative_to(PLUGIN_SRC).as_posix()
        for path in (PLUGIN_SRC / "sd_mcp_bridge").rglob("*.py")
        if path.name != "__init__.py" or path.parent != PLUGIN_SRC / "sd_mcp_bridge"
    )
    # Designer looks up <archive stem>/pluginInfo.json and imports that module.
    name = PLUGIN_SRC.name
    return _archive(out_dir / f"{name}.sdplugin", PLUGIN_SRC, files, name + "/")


def build_antigravity_plugin_zip(out_dir: Path) -> Path:
    manifest = AGY_PLUGIN_SRC / "plugin.json"
    version = _version(manifest)
    name = AGY_PLUGIN_SRC.name
    if json.loads(manifest.read_text(encoding="utf-8"))["name"] != name:
        raise ValueError("Antigravity plugin directory must match its manifest name.")
    files = ["plugin.json", "mcp_config.json", "rules/AGENTS.md", "skills/substance-designer/SKILL.md"]
    return _archive(out_dir / f"antigravity-{name}-{version}.zip", AGY_PLUGIN_SRC, files, name + "/")


def build_all(out_dir: Path) -> dict[str, Path]:
    return {
        "sdplugin": build_sdplugin(out_dir),
        "antigravity_plugin": build_antigravity_plugin_zip(out_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build release archives for sd_mcp_bridge and Antigravity plugin"
    )
    parser.add_argument(
        "--out-dir", default=str(REPO_ROOT / "dist"), help="Output directory (default: dist/)"
    )
    args = parser.parse_args(argv)

    results = build_all(Path(args.out_dir))
    for label, path in results.items():
        print(f"Built {label}: {path} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

