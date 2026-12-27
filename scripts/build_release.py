#!/usr/bin/env python3
"""Build the offline server wheel and the two client plugin archives.

Outputs (under dist/ by default):
  - sd_mcp_server-<version>-*.whl (includes the Windows CPU runtime and Bekko index)
  - sd_mcp_bridge.sdplugin        (Adobe Substance 3D Designer plugin archive)
  - antigravity-substance-designer-mcp-<version>.zip  (Antigravity Plugin bundle)

Usage:
    uv run --no-sync python scripts/build_release.py
    uv run --no-sync python scripts/build_release.py --plugins-only --out-dir dist
"""

from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SRC = REPO_ROOT / "packages/sd-mcp-server/src/sd_mcp_server"
THUMBNAIL_CHECKS = SERVER_SRC / "recipes/thumbnail_data.py"
CATALOGS = REPO_ROOT / "knowledge/material-recipes"
SERVER_MEMBER = re.compile(
    r"sd_mcp_server/(?:\w+/)*\w+\.py"
    r"|sd_mcp_server/guides/[\w-]+\.md"
)
WHEEL_METADATA = re.compile(
    r"sd_mcp_server-[\w.+-]+\.dist-info/(?:METADATA|RECORD|WHEEL|entry_points\.txt|licenses/LICENSE)"
)
PLUGIN_SRC = REPO_ROOT / "packages" / "sd-mcp-plugin" / "sd_mcp_bridge"
AGY_PLUGIN_SRC = (
    REPO_ROOT / "integrations" / "antigravity" / "plugin" / "substance-designer-mcp"
)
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
    files = [
        "plugin.json",
        "mcp_config.json",
        "rules/AGENTS.md",
        "skills/substance-designer/SKILL.md",
    ]
    return _archive(
        out_dir / f"antigravity-{name}-{version}.zip", AGY_PLUGIN_SRC, files, name + "/"
    )


def build_all(out_dir: Path) -> dict[str, Path]:
    """Build just the two plugins for existing callers."""
    return {
        "sdplugin": build_sdplugin(out_dir),
        "antigravity_plugin": build_antigravity_plugin_zip(out_dir),
    }


def _verify_server_wheel(wheel: Path) -> None:
    """Compare the checked source data and the actual packaged bytes, including DLLs."""
    expected = {
        "sd_mcp_server/LICENSE": LICENSE_FILE,
        "sd_mcp_server/recipes/recipes.json": CATALOGS / "recipes.json",
        "sd_mcp_server/recipes/materials.json": CATALOGS / "materials.json",
    }
    checks = runpy.run_path(str(THUMBNAIL_CHECKS))
    for path in checks["validate_thumbnails"](SERVER_SRC / "recipes/thumbnails", CATALOGS):
        expected[path.relative_to(SERVER_SRC.parent).as_posix()] = path
    for path in SERVER_SRC.rglob("*"):
        name = path.relative_to(SERVER_SRC.parent).as_posix()
        if path.is_file() and (
            name.startswith("sd_mcp_server/knowledge/bekko/")
            or SERVER_MEMBER.fullmatch(name)
        ):
            expected[name] = path
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate server wheel member")
        for name in names:
            source = expected.pop(name, None)
            if source is None:
                if not WHEEL_METADATA.fullmatch(name):
                    raise ValueError(f"Unexpected server wheel member: {name}")
                continue
            with archive.open(name) as packed, source.open("rb") as original:
                while chunk := original.read(1024 * 1024):
                    if packed.read(len(chunk)) != chunk:
                        raise ValueError(f"Mismatched server wheel member: {name}")
                if packed.read(1):
                    raise ValueError(f"Unexpected trailing bytes: {name}")
        if expected:
            raise ValueError(f"Missing server wheel members: {sorted(expected)}")


def build_release(out_dir: Path) -> dict[str, Path]:
    """Verify the index and stage all three archives before replacing prior releases."""
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts/build_vector_index.py"), "--check"],
        cwd=REPO_ROOT,
        check=True,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir.resolve()) as temp:
        staged = Path(temp)
        subprocess.run(
            ["uv", "build", "--wheel", "--package", "sd-mcp-server", "--out-dir", temp],
            cwd=REPO_ROOT,
            check=True,
        )
        wheels = list(staged.glob("*.whl"))
        if len(wheels) != 1 or not wheels[0].name.startswith("sd_mcp_server-"):
            raise ValueError("Expected exactly one sd_mcp_server wheel")
        _verify_server_wheel(wheels[0])
        artifacts = {"server_wheel": wheels[0], **build_all(staged)}
        for path in artifacts.values():
            os.replace(path, out_dir / path.name)
        return {label: out_dir / path.name for label, path in artifacts.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the MCP server wheel, Designer bridge and Antigravity plugin"
    )
    parser.add_argument(
        "--plugins-only",
        action="store_true",
        help="Skip the server wheel and vector index check",
    )
    parser.add_argument(
        "--out-dir",
        default=str(REPO_ROOT / "dist"),
        help="Output directory (default: dist/)",
    )
    args = parser.parse_args(argv)

    try:
        builder = build_all if args.plugins_only else build_release
        results = builder(Path(args.out_dir))
    except (
        OSError,
        ValueError,
        subprocess.CalledProcessError,
        zipfile.BadZipFile,
    ) as exc:
        print(f"Release failed: {exc}", file=sys.stderr)
        return 1
    for label, path in results.items():
        print(f"Built {label}: {path} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
