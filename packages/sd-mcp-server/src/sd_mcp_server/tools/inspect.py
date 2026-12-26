from __future__ import annotations

from typing import Any, Literal, Optional

from mcp.types import CallToolResult

from ..catalog import NodeCatalog
from ..catalog.atomic_nodes import canonical_uri
from ..protocol import BridgeRPCError, ErrorCode
from ..recipes.library import recipe_detail, recipe_page
from ..rpc_client import BridgeClientManager
from ..recipes.thumbnail import read_thumbnail
from .common import image_and_text_result, error_result, ok_result, run_bridge_tool


def register_inspect_tools(
    mcp: Any,
    client: BridgeClientManager,
    catalog: NodeCatalog,
) -> None:
    @mcp.tool()
    def sd_list_instances() -> CallToolResult:
        """Discover reachable local Substance 3D Designer MCP plugin instances.

        Read-only. Never returns authentication credentials. Use this first when
        multiple Designer windows may be open to pick an explicit instance_id.
        """
        instances = client.list_instances()
        return ok_result(
            {
                "server_online": True,
                "instances": instances,
                "reachable_count": sum(1 for item in instances if item.get("reachable")),
            }
        )

    @mcp.tool()
    def sd_get_status(
        instance_id: Optional[str] = None,
        include_capabilities: bool = True,
    ) -> CallToolResult:
        """Check MCP server and Substance Designer connection, version, active graph, permissions, and capabilities.

        Read-only. Works even when Designer is offline, clearly distinguishing server availability
        from plugin connectivity.
        """
        try:
            data = client.call(
                "workspace.get_status",
                {"include_capabilities": include_capabilities},
                instance_id=instance_id,
            )
            data["server_online"] = True
            data["plugin_connected"] = True
            return ok_result(data)
        except BridgeRPCError as err:
            if err.error_type in ("PLUGIN_OFFLINE", "PLUGIN_UNREACHABLE"):
                return ok_result(
                    {
                        "server_online": True,
                        "plugin_connected": False,
                        "error_type": err.error_type,
                        "message": err.message,
                        "instances": client.list_instances(),
                        "suggestion": err.data.get("suggestion"),
                    }
                )
            return error_result(err)

    @mcp.tool()
    def sd_get_operation_status(
        operation_id: str,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Query the execution status of a previously submitted write operation without replaying it.

        Read-only. Call this after OUTCOME_UNKNOWN or a disconnect/timeout using the original
        instance_id and operation_id before retrying any write.
        """
        return run_bridge_tool(
            lambda: client.call(
                "operation.status",
                {"operation_id": operation_id},
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_get_selection(
        instance_id: Optional[str] = None,
        graph_id: Optional[str] = None,
        explorer_id: Optional[int] = None,
    ) -> CallToolResult:
        """Read currently selected nodes and annotations in the active Designer graph (and optional Explorer).

        Read-only. Returns an empty list when nothing is selected; never treats empty selection as the whole graph.
        """
        params: dict[str, Any] = {}
        if graph_id is not None:
            params["graph_id"] = graph_id
        if explorer_id is not None:
            params["explorer_id"] = explorer_id
        return run_bridge_tool(
            lambda: client.call("workspace.get_selection", params, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_list_packages(
        instance_id: Optional[str] = None,
        include_system: bool = False,
    ) -> CallToolResult:
        """List open .sbs packages, their package revisions, paths, modified flags, and compositing graphs.

        Read-only.
        """
        return run_bridge_tool(
            lambda: client.call(
                "workspace.list_packages",
                {"include_system": include_system},
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_get_graph_summary(
        instance_id: Optional[str] = None,
        graph_id: Optional[str] = None,
        include_selection: bool = False,
    ) -> CallToolResult:
        """Return a compact topological summary and current revision token for a compositing graph.

        Read-only. Includes nodes, connections, annotations, PBR outputs, exposed inputs, and
        the strict revision token required as expected_revision for subsequent edits.
        """
        params: dict[str, Any] = {"include_selection": include_selection}
        if graph_id is not None:
            params["graph_id"] = graph_id
        return run_bridge_tool(
            lambda: client.call("workspace.get_graph_summary", params, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_get_node_detail(
        node_ids: list[str],
        graph_id: Optional[str] = None,
        only_non_default: bool = True,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Inspect detailed input/output properties, inheritance methods, annotations, and function-graph flags for nodes.

        Read-only. Respects isFunctionOnly() and never reads raw values on function-controlled properties.
        """
        params: dict[str, Any] = {
            "node_ids": node_ids,
            "only_non_default": only_non_default,
        }
        if graph_id is not None:
            params["graph_id"] = graph_id
        return run_bridge_tool(
            lambda: client.call("graph.get_node_detail", params, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_search_nodes(
        query: str,
        category: Optional[str] = None,
        limit: int = 15,
        include_hidden: bool = False,
    ) -> CallToolResult:
        """Search atomic ('sbs::compositing::*') and indexed library ('library://<alias>/<pkg.sbs>#<graph>') nodes.

        Read-only (runs locally on MCP Server catalog). Call sd_refresh_node_catalog if library nodes
        have not been scanned yet. Filters hideInLibrary=1 legacy nodes by default.
        """
        matches = catalog.search(
            query,
            category=category,
            limit=limit,
            include_hidden=include_hidden,
        )
        return ok_result(
            {
                "query": query,
                "category": category,
                "count": len(matches),
                "catalog_total_nodes": len(catalog._entries_by_uri),
                "results": matches,
            }
        )

    @mcp.tool()
    def sd_inspect_node_schema(
        type_uri: str,
        instance_id: Optional[str] = None,
        source: Literal["auto", "local", "live"] = "auto",
    ) -> CallToolResult:
        """Inspect full input/output pin names, channel types, parameter defaults, ranges, and enums for a node type.

        Auto checks atomic definitions in Designer when online. Library entries prefer local XML.
        Select local for purely offline use or live to require an isolated Designer probe.
        """
        type_uri = canonical_uri(type_uri)
        entry = catalog.get_entry(type_uri)
        if source == "local" or (source == "auto" and entry and entry["kind"] != "atomic"):
            if entry:
                return ok_result({"source": "local_catalog", **entry})
            return error_result(BridgeRPCError(ErrorCode.NODE_DEFINITION_NOT_FOUND,
                "NODE_DEFINITION_NOT_FOUND", f"Unknown local node '{type_uri}'."))

        try:
            live = client.call(
                "catalog.inspect_node_schema",
                {"type_uri": type_uri},
                instance_id=instance_id,
            )
            if entry:
                # Keep semantic channel hints only for pins the host actually reports.
                for direction in ("inputs", "outputs"):
                    hints = {p["id"]:p["channel"] for p in entry[direction] if "channel" in p}
                    for pin in live.get(direction, []):
                        if pin["id"] in hints:
                            pin.setdefault("channel", hints[pin["id"]])
                live.setdefault("identifier", entry["identifier"])
            return ok_result(live)
        except BridgeRPCError as err:
            if source == "auto" and err.error_type in ("PLUGIN_OFFLINE", "PLUGIN_UNREACHABLE"):
                if entry:
                    return ok_result({"source":"local_catalog", "live_unavailable":err.error_type, **entry})
                return error_result(
                    BridgeRPCError(
                        ErrorCode.NODE_DEFINITION_NOT_FOUND,
                        "NODE_DEFINITION_NOT_FOUND",
                        f"Node '{type_uri}' not in local catalog and Designer plugin is offline.",
                        data={"type_uri": type_uri, "suggestion": "Run sd_refresh_node_catalog when Designer is online."},
                    )
                )
            return error_result(err)

    @mcp.tool()
    def sd_list_recipes(
        category: Optional[str] = None,
        query: Optional[str] = None,
        difficulty: Optional[str] = None,
        offset: int = 0,
        limit: int = 5,
        detail: Literal["compact", "summary", "full"] = "compact",
    ) -> CallToolResult:
        """Rank English/Chinese matches (all terms). Follow next_offset. Limit 1..20, capped at 5 for summary and 2 for full DSL."""
        return run_bridge_tool(lambda: recipe_page(
            category=category, query=query, difficulty=difficulty, offset=offset, limit=limit, detail=detail
        ))

    @mcp.tool()
    def sd_get_recipe(
        recipe_id: str,
        detail: Optional[Literal["compact", "summary", "full"]] = None,
        thumbnail: bool = False,
    ) -> CallToolResult:
        """Use summary for inputs/outputs and controls. Defaults to full DSL, or compact with thumbnail=true for an offline sample PNG."""
        if not thumbnail:
            return run_bridge_tool(lambda: recipe_detail(recipe_id, detail or "full"))
        try:
            png, preview=read_thumbnail(recipe_id)
            metadata=recipe_detail(recipe_id,detail or "compact")
            return image_and_text_result(png,{**metadata,"thumbnail":preview})
        except BridgeRPCError as err:
            return error_result(err)
