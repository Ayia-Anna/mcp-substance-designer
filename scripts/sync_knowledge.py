#!/usr/bin/env python3
"""Synchronize shared knowledge/ SSOT and LICENSE into MCP server guides/recipes, Codex Skills,
Antigravity Skills/Rules, and the Antigravity Plugin bundle.

Usage:
    uv run python scripts/sync_knowledge.py           # Generate / update artifacts
    uv run python scripts/sync_knowledge.py --check   # Verify zero drift (for CI)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
KNOWLEDGE_DIR = REPO_ROOT / "knowledge"
LICENSE_FILE = REPO_ROOT / "LICENSE"
GUIDES_OUT = REPO_ROOT / "packages" / "sd-mcp-server" / "src" / "sd_mcp_server" / "guides"
CODEX_SKILL_DIR = REPO_ROOT / "integrations" / "codex" / "skills" / "substance-designer"
AGY_SKILL_DIR = REPO_ROOT / "integrations" / "antigravity" / "skills" / "substance-designer"
AGY_RULES_DIR = REPO_ROOT / "integrations" / "antigravity" / "rules"
AGY_PLUGIN_DIR = REPO_ROOT / "integrations" / "antigravity" / "plugin" / "substance-designer-mcp"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def build_expected_files() -> dict[Path, str]:
    pbr_src = (KNOWLEDGE_DIR / "pbr-workflows" / "pbr-best-practices.md").read_text(encoding="utf-8")
    api_src = (KNOWLEDGE_DIR / "designer-api" / "api-conventions.md").read_text(encoding="utf-8")
    recipes_src = (KNOWLEDGE_DIR / "material-recipes" / "recipes.json").read_text(encoding="utf-8")
    # Check sources before replacing any generated copies, including retired DSL links.
    sys.path.insert(0, str(GUIDES_OUT.parent.parent))
    from sd_mcp_server.knowledge.index import Index
    material_src = (KNOWLEDGE_DIR / "material-recipes" / "materials.json").read_text(encoding="utf-8")
    Index(json.loads(material_src), json.loads(recipes_src)["recipes"])

    combined_hash = _sha256("\n".join((pbr_src, api_src, recipes_src, material_src)))
    banner = f"<!-- Generated from knowledge/ (digest: {combined_hash}) by scripts/sync_knowledge.py. Do not edit directly. -->\n\n"

    skill_body = (
        "---\n"
        "name: substance-designer\n"
        "description: Build, inspect, organize, and QA procedural PBR material graphs in Adobe Substance 3D Designer via MCP.\n"
        "---\n\n"
        + banner
        + pbr_src.strip()
        + "\n\n---\n\n"
        + api_src.strip()
        + "\n"
    )

    agy_rule_body = (
        banner
        + "# Substance 3D Designer MCP Safety Rules\n\n"
        "- Search sd_search_knowledge for techniques or symptoms, follow sd_get_material_guide, and inspect sd_plan_material offline. Resolve unbound channels and preflight apply_args with sd_apply_recipe, graph_id and expected_revision. Plans grant no write permissions.\n"
        "- Rules do not grant tool permissions; rely on client tool allowlists and plugin authorization.\n"
        "- Always confirm target `instance_id` via `sd_list_instances` when multiple Designer windows are open.\n"
        "- Always dry-run `sd_build_graph_batch(dry_run=true)` before committing multi-node edits.\n"
        "- Never blindly replay a write after timeout/disconnect; inspect `sd_get_operation_status` first.\n"
        "- When `sd_get_selection` returns an empty list, never assume the whole graph is selected.\n"
        "- Search with `sd_list_recipes`, read `sd_get_recipe(detail='summary')`, refresh the builtin catalog and preflight `sd_apply_recipe` or `sd_compose_recipes` with dry_run=true before committing. Request thumbnail=true only for visual selection.\n"
    )

    expected: dict[Path, str] = {
        GUIDES_OUT / "pbr-best-practices.md": banner + pbr_src,
        GUIDES_OUT / "api-conventions.md": banner + api_src,
        CODEX_SKILL_DIR / "SKILL.md": skill_body,
        AGY_SKILL_DIR / "SKILL.md": skill_body,
        AGY_RULES_DIR / "substance-designer-safety.md": agy_rule_body,
        AGY_PLUGIN_DIR / "skills" / "substance-designer" / "SKILL.md": skill_body,
        AGY_PLUGIN_DIR / "rules" / "AGENTS.md": agy_rule_body,
    }
    if LICENSE_FILE.is_file():
        expected[AGY_PLUGIN_DIR / "LICENSE"] = LICENSE_FILE.read_text(encoding="utf-8")
    return expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync knowledge/ SSOT to MCP guides, recipes, and client skills")
    parser.add_argument("--check", action="store_true", help="Exit non-zero if any generated file is out of sync")
    args = parser.parse_args(argv)

    expected = build_expected_files()
    drifted: list[Path] = []

    for target, content in expected.items():
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current != content:
            drifted.append(target)
            if not args.check:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                print(f"Synced: {target.relative_to(REPO_ROOT)}")

    if args.check:
        if drifted:
            print("Knowledge drift detected in:", file=sys.stderr)
            for path in drifted:
                print(f"  - {path.relative_to(REPO_ROOT)}", file=sys.stderr)
            return 1
        print(f"OK: {len(expected)} generated files are in sync with knowledge/.")
        return 0

    if not drifted:
        print(f"Already up to date ({len(expected)} files).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
