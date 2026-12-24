#!/usr/bin/env python3
"""Install, symlink, or uninstall the Substance 3D Designer MCP bridge plugin."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PARENT = REPO_ROOT / "packages" / "sd-mcp-plugin"
PLUGIN_SRC = PLUGIN_PARENT / "sd_mcp_bridge"


def default_plugins_dir() -> Path:
    system = platform.system()
    home = Path.home()
    if system == "Windows":
        docs = Path(os.environ.get("USERPROFILE", str(home))) / "Documents"
        return docs / "Adobe" / "Adobe Substance 3D Designer" / "plugins"
    if system == "Darwin":
        return home / "Documents" / "Adobe" / "Adobe Substance 3D Designer" / "plugins"
    return home / ".local" / "share" / "Adobe" / "Adobe Substance 3D Designer" / "plugins"


def validate_plugin_source() -> dict:
    info_file = PLUGIN_SRC / "pluginInfo.json"
    if not info_file.exists():
        raise FileNotFoundError(f"Missing pluginInfo.json at {info_file}")
    meta = json.loads(info_file.read_text(encoding="utf-8"))
    name = meta.get("name")
    if not name or not (PLUGIN_SRC / name / "__init__.py").exists():
        raise FileNotFoundError(f"Plugin package '{name}' not found under {PLUGIN_SRC}")
    return meta


def _checked_destination(target_root: Path) -> Path:
    dest = target_root.resolve() / "sd_mcp_bridge"
    if dest.is_symlink():
        return dest  # Only unlink the symlink itself.
    resolved = dest.resolve()
    source = PLUGIN_SRC.resolve()
    if resolved == source or resolved in source.parents or source in resolved.parents:
        raise ValueError("Installation target overlaps the plugin source tree")
    if resolved != dest:
        raise ValueError("Refusing to replace a redirected plugin directory")
    if dest.exists():
        info = dest / "pluginInfo.json"
        if not info.is_file() or json.loads(info.read_text(encoding="utf-8")).get("name") != dest.name:
            raise ValueError("Refusing to remove a directory without matching plugin metadata")
    return dest


def install(target_root: Path, mode: str, force: bool) -> Path:
    meta = validate_plugin_source()
    dest = _checked_destination(target_root)
    target_root.mkdir(parents=True, exist_ok=True)

    if dest.exists() or dest.is_symlink():
        if not force:
            raise FileExistsError(f"Destination already exists: {dest}. Pass --force to replace it.")
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        else:
            shutil.rmtree(dest)

    if mode == "symlink":
        os.symlink(PLUGIN_SRC, dest, target_is_directory=True)
    else:
        shutil.copytree(
            PLUGIN_SRC,
            dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )

    print(f"Installed {meta['name']} v{meta['version']} ({mode}) -> {dest}")
    print("\nNext steps inside Adobe Substance 3D Designer:")
    print(f"1. Ensure '{target_root}' is listed in Edit -> Preferences -> Projects -> Python")
    print(f"   (or set SBS_DESIGNER_PYTHON_PATH={target_root} before launching Designer).")
    print("2. Open Tools -> Plugin Manager and enable 'sd_mcp_bridge'.")
    return dest


def uninstall(target_root: Path) -> None:
    dest = _checked_destination(target_root)
    if not dest.exists() and not dest.is_symlink():
        print(f"Plugin not present at {dest}")
        return
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    else:
        shutil.rmtree(dest)
    print(f"Removed plugin at {dest}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install sd_mcp_bridge into Substance 3D Designer")
    parser.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Target Designer Python plugins directory (defaults to user Documents plugins dir).",
    )
    parser.add_argument(
        "--mode",
        choices=["copy", "symlink"],
        default="copy",
        help="Install by copying files (default) or creating a directory symlink.",
    )
    parser.add_argument("--force", action="store_true", help="Replace existing installation.")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed plugin.")
    parser.add_argument(
        "--print-env",
        action="store_true",
        help="Print SBS_DESIGNER_PYTHON_PATH command for loading directly from this repo without copying.",
    )
    args = parser.parse_args(argv)

    if args.print_env:
        validate_plugin_source()
        print("# PowerShell:")
        print(f'$env:SBS_DESIGNER_PYTHON_PATH = "{PLUGIN_PARENT}"')
        print("# Bash / Zsh:")
        print(f'export SBS_DESIGNER_PYTHON_PATH="{PLUGIN_PARENT}"')
        return 0

    target_root = (args.target or default_plugins_dir()).expanduser().resolve()
    if args.uninstall:
        uninstall(target_root)
    else:
        install(target_root, mode=args.mode, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
