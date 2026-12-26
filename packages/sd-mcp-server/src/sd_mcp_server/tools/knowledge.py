"""Read-only, offline discovery and planning. No bridge capability required."""

from typing import Any, Literal

from mcp.types import CallToolResult, ToolAnnotations

from ..knowledge.index import index
from ..knowledge.plan import plan_material
from ..protocol import BridgeRPCError, ErrorCode
from .common import error_result, ok_result


def _offline(fn, **args):
    try:
        return ok_result(fn(**args))
    except BridgeRPCError as exc:
        return error_result(exc)
    except ValueError as exc:
        return error_result(
            BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", str(exc))
        )


def register_knowledge_tools(mcp, search):
    offline = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )

    @mcp.tool(annotations=offline)
    def sd_search_knowledge(
        query: str = "",
        kind: str = "",
        channel: str = "",
        category: str = "",
        limit: int = 6,
        offset: int = 0,
        mode: Literal["hybrid", "keyword"] = "hybrid",
    ) -> CallToolResult:
        """Search material, assembly, technique, recipe or diagnostic IDs in English or Chinese. Offline hybrid search falls back to keywords. Use mode=keyword for literal lookup. Filter by kind, channel or category. Follow IDs with sd_get_material_guide."""
        return _offline(
            index().search,
            query=query,
            kind=kind,
            channel=channel,
            category=category,
            limit=limit,
            offset=offset,
            ranker=search.rank if mode == "hybrid" else None,
        )

    @mcp.tool(annotations=offline)
    def sd_get_material_guide(ids: list[str]) -> CallToolResult:
        """Inspect 1..6 unique knowledge IDs. Returns use, checks, upstream dependencies, used_by and available offline calls. Options are alternatives."""
        return _offline(index().guides, ids=ids)

    @mcp.tool(annotations=offline)
    def sd_plan_material(
        id: str,
        base: str | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
        strength: float = 1.0,
        color: list[float] | None = None,
        normal_y: str = "directx",
        output_nodes: dict[str, str] | list[dict[str, Any]] | None = None,
        required_channels: list[str] | None = None,
        detail: str = "summary",
        color_space: str = "raw",
    ) -> CallToolResult:
        """Offline material/assembly plan. Pass template outputs or a channel-to-ID map. RGB defaults to raw graph values. Use sd_apply_recipe with the same ID and options for online preflight. Request detail='full' only for custom DSL edits."""
        return _offline(
            plan_material,
            id=id,
            base=base,
            overrides=overrides,
            strength=strength,
            color=color,
            color_space=color_space,
            normal_y=normal_y,
            output_nodes=output_nodes,
            required_channels=required_channels,
            detail=detail,
        )
