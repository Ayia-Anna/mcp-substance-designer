from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .catalog import NodeCatalog
from .protocol import BridgeRPCError
from .recipes import get_recipe, list_recipe_categories, list_recipes
from .rpc_client import BridgeClientManager

GUIDES_DIR = Path(__file__).resolve().parent / "guides"


def _read_guide(filename: str, fallback: str) -> str:
    path = GUIDES_DIR / filename
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        pass
    return fallback


def register_resources_and_prompts(
    mcp: Any,
    client: BridgeClientManager,
    catalog: NodeCatalog,
    *,
    compact: bool = False,
) -> None:
    # ------------------------------------------------------------------
    # MCP Resources (DESIGN.md Section 7.2)
    # ------------------------------------------------------------------
    @mcp.resource("sd://workspace/status")
    def resource_workspace_status() -> str:
        """Current Substance Designer connection, version, open packages, and active graph status."""
        try:
            data = client.call("workspace.get_status", {"include_capabilities": True})
            data["server_online"] = True
            data["plugin_connected"] = True
            return json.dumps(data, ensure_ascii=False, indent=2)
        except BridgeRPCError as err:
            return json.dumps(
                {
                    "server_online": True,
                    "plugin_connected": False,
                    "error_type": err.error_type,
                    "message": err.message,
                },
                ensure_ascii=False,
                indent=2,
            )

    @mcp.resource("sd://graph/active/summary")
    def resource_active_graph_summary() -> str:
        """Compact topological summary and strict revision of the currently active graph."""
        try:
            data = client.call("workspace.get_graph_summary", {"include_selection": True, "internal_preflight": True})
            return json.dumps(data, ensure_ascii=False, indent=2)
        except BridgeRPCError as err:
            return json.dumps(err.to_payload(), ensure_ascii=False, indent=2)

    @mcp.resource("sd://catalog/atomic-nodes")
    def resource_atomic_nodes() -> str:
        """Reference list of all sbs::compositing::* atomic nodes and their pins."""
        return json.dumps(
            {"atomic_nodes": catalog.list_atomic_nodes()},
            ensure_ascii=False,
            indent=2,
        )

    @mcp.resource("sd://catalog/categories")
    def resource_catalog_categories() -> str:
        """Category summary and sample nodes from the indexed Designer node catalog."""
        return json.dumps(catalog.list_categories(), ensure_ascii=False, indent=2)

    @mcp.resource("sd://guides/pbr-best-practices")
    def resource_pbr_guide() -> str:
        """Substance Designer PBR procedural material authoring workflow guide."""
        return _read_guide(
            "pbr-best-practices.md",
            "# PBR Best Practices\nBuild Height first (macro -> meso -> micro), derive Normal/AO/Curvature, then drive BaseColor and Roughness.",
        )

    @mcp.resource("sd://guides/api-conventions")
    def resource_api_conventions() -> str:
        """Substance Designer API conventions, $outputsize log2 rules, and pitfall checklist."""
        return _read_guide(
            "api-conventions.md",
            "# Designer API Conventions\nAlways verify node schemas via sd_inspect_node_schema and pass expected_revision on every write.",
        )

    @mcp.resource("sd://recipes/index")
    def resource_recipes_index() -> str:
        """Index of verified procedural material subgraph recipes ready for sd_build_graph_batch."""
        return json.dumps(
            {"categories": list_recipe_categories(), "recipes": list_recipes()},
            ensure_ascii=False,
            indent=2,
        )

    @mcp.resource("sd://recipes/{recipe_id}")
    def resource_recipe_detail(recipe_id: str) -> str:
        """Full sd_build_graph_batch DSL recipe payload for a specific material recipe."""
        rec = get_recipe(recipe_id)
        if rec is None:
            return json.dumps(
                {"error": "RECIPE_NOT_FOUND", "recipe_id": recipe_id},
                ensure_ascii=False,
                indent=2,
            )
        return json.dumps(rec, ensure_ascii=False, indent=2)

    # ------------------------------------------------------------------
    # MCP Prompts (DESIGN.md Section 7.3)
    # ------------------------------------------------------------------
    if compact:
        @mcp.prompt()
        def plan_material_preset(material_description: str) -> str:
            """Plan a material from the catalog and identify missing capabilities."""
            return (
                f"Material request: {material_description}\n"
                "Search sd_search_knowledge, inspect sd_get_material_guide and call sd_plan_material. "
                "Report unsupported effects. Where available, pass free template outputs as output_nodes "
                "and preflight apply_args with sd_apply_recipe, graph_id and expected_revision. "
                "After an authorized write use sd_plan_material_review and sd_review_material if available."
            )

        return

    @mcp.prompt()
    def create_pbr_material(
        material_description: str,
        style: str = "realistic",
        target_engine: str = "unreal",
    ) -> str:
        """Step-by-step expert workflow to author a procedural PBR material graph in Substance Designer."""
        normal_fmt = "directx" if target_engine.lower() in ("unreal", "ue", "ue5", "directx") else "opengl"
        return (
            f"Create a procedural PBR material in Adobe Substance 3D Designer:\n"
            f"- Material: {material_description}\n"
            f"- Visual style: {style}\n"
            f"- Target engine: {target_engine} (normal_format={normal_fmt})\n\n"
            "Search sd_search_knowledge and read sd_get_material_guide. For a supported assembly use "
            "sd_plan_material offline, inspect unbound and unsupported channels. Preflight apply_args with "
            "sd_apply_recipe, graph_id and expected_revision. Use detail='full' for custom batch edits.\n"
            "1. Call sd_list_instances and sd_get_status to confirm target instance and capabilities.\n"
            "2. Create an isolated package/graph (sd_create_package or sd_create_graph with template='pbr_metallic_roughness') and normalize outputs with sd_setup_pbr_outputs.\n"
            "3. Call sd_refresh_node_catalog (if needed), then sd_search_nodes + sd_inspect_node_schema to verify exact library:// URIs and pin IDs before referencing any node.\n"
            "4. Build the Height chain first (macro -> meso -> micro) using sd_build_graph_batch(dry_run=true) first, inspect conflicts/warnings, then commit with dry_run=false and a unique operation_id.\n"
            "5. Visually inspect the Height node with sd_preview_node AND quantitatively check dynamic range + seams with sd_analyze_texture(checks=['histogram', 'tiling']).\n"
            "6. Derive Normal, Ambient Occlusion, BaseColor, and Roughness in modular batches framed cleanly with auto_layout=true.\n"
            "7. Inspect all outputs together via sd_preview_contact_sheet and run sd_analyze_texture(checks=['normal']) on Normal.\n"
            "8. Never blindly retry after timeout/disconnect: call sd_get_operation_status first."
        )

    @mcp.prompt()
    def audit_and_fix_material() -> str:
        """Audit the active Substance Designer PBR graph for seams, clipping, normal validity, and roughness sanity."""
        return (
            "Audit the active Substance 3D Designer material graph:\n"
            "Use sd_plan_material_review, read relevant knowledge hints with sd_get_material_guide "
            "and select available sd_review_material pages. Never infer a pass from a skipped check.\n"
            "1. Call sd_get_status and sd_get_graph_summary(include_selection=true) to inspect the graph and outputs.\n"
            "2. Call sd_preview_contact_sheet on the PBR output nodes to inspect visual consistency.\n"
            "3. Call sd_analyze_texture on Height/Roughness (checks=['histogram', 'tiling', 'pbr_range']), "
            "BaseColor (checks=['histogram', 'tiling', 'pbr_range']), and Normal (checks=['normal', 'tiling']).\n"
            "4. Summarize concrete defects (seams, clipped dynamic range, flat roughness, non-unit normals) "
            "and propose minimal, revision-safe fixes before editing."
        )

    @mcp.prompt()
    def expose_sbsar_controls(target_parameters: str = "") -> str:
        """Identify key artistic parameters in the current graph and plan SBSAR control exposure."""
        extra = f"\nRequested focus controls: {target_parameters}" if target_parameters else ""
        return (
            "Inspect the active Substance 3D Designer graph and plan clean SBSAR user controls:"
            f"{extra}\n"
            "1. Call sd_get_graph_summary(include_selection=true) and sd_get_node_detail on key generator/filter nodes.\n"
            "2. Group proposed controls logically (Pattern, Weathering, Color, Surface Roughness) with clear labels, min/max ranges, and defaults.\n"
            "3. Check whether any target parameter is already function-controlled (has_function_graph=true) before proposing changes."
        )
