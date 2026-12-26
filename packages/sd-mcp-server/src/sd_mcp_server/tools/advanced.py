from __future__ import annotations

from typing import Any, Literal, Optional

from mcp.types import CallToolResult

from ..rpc_client import BridgeClientManager
from .atomic_edits import edit_existing
from .common import ensure_operation_id, run_bridge_tool


def register_advanced_tools(mcp: Any, client: BridgeClientManager) -> None:
    @mcp.tool()
    def sd_set_graph_properties(
        graph_id: str,
        expected_revision: str,
        default_parent_size: Optional[Any] = None,
        graph_type: Optional[str] = None,
        properties: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
        generate_thumbnail: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Update graph-level default parent size, graph type, base properties ($outputsize/$format), metadata, or trigger async thumbnail generation.

        Write operation inside UndoGroup with compensation. Requires explicit graph_id and expected_revision.
        """
        def _exec() -> dict[str, Any]:
            op_id = ensure_operation_id(operation_id, "set_graph_props")
            has_edits = any(x is not None for x in (default_parent_size, graph_type, properties, metadata))
            res: dict[str, Any] = {"graph_id": graph_id, "updated": {}}
            if has_edits:
                payload: dict[str, Any] = {
                    "graph_id": graph_id,
                    "expected_revision": expected_revision,
                    "conflict_policy": conflict_policy,
                    "operation_id": op_id,
                }
                if default_parent_size is not None:
                    payload["default_parent_size"] = default_parent_size
                if graph_type is not None:
                    payload["graph_type"] = graph_type
                if properties is not None:
                    payload["properties"] = properties
                if metadata is not None:
                    payload["metadata"] = metadata
                res = client.call("workspace.set_graph_properties", payload, instance_id=instance_id)
            if generate_thumbnail:
                res["thumbnail"] = client.call(
                    "graph.generate_thumbnail",
                    {
                        "graph_id": graph_id,
                        "operation_id": f"{op_id}.thumbnail" if has_edits else op_id,
                        "expected_revision": res.get("revision", expected_revision),
                        "conflict_policy": conflict_policy,
                    },
                    instance_id=instance_id,
                )
            return res

        return run_bridge_tool(_exec)

    @mcp.tool()
    def sd_expose_parameter(
        graph_id: str,
        expected_revision: str,
        node_id: str,
        param_id: str,
        expose_id: str,
        label: str,
        group: Optional[str] = None,
        min: Optional[float] = None,
        max: Optional[float] = None,
        step: Optional[float] = None,
        clamp: Optional[bool] = None,
        default: Optional[Any] = None,
        replace_function: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Expose a node scalar/vector parameter as a graph-level SBSAR input with label, group, and bounds.

        Existing functions are protected even with replace_function=True.
        Creates the graph input property, sets property annotations, attaches an SDSBSFunctionGraph
        reading the exposed variable, and marks the function node as output via setOutputNode(True).
        Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "expose_param")
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "expected_revision": expected_revision,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
            "node_id": node_id,
            "param_id": param_id,
            "expose_id": expose_id,
            "label": label,
            "replace_function": replace_function,
        }
        for key, val in (
            ("group", group),
            ("min", min),
            ("max", max),
            ("step", step),
            ("clamp", clamp),
            ("default", default),
        ):
            if val is not None:
                payload[key] = val
        return run_bridge_tool(
            lambda: edit_existing(client, "graph.expose_parameter", payload, instance_id)
        )

    @mcp.tool()
    def sd_edit_function_graph(
        graph_id: str,
        expected_revision: str,
        node_id: str,
        param_id: str,
        expression_ast: dict[str, Any],
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Compile a JSON expression AST for a writable parameter without an existing function graph.

        Supported AST ops: const, get_var, add, sub, mul, div, min, max, dot, neg, abs, floor, ceil,
        sin, cos, sqrt, lerp, if_else. Always marks the root expression node via setOutputNode(True).
        Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "edit_fn_graph")
        return run_bridge_tool(
            lambda: edit_existing(
                client,
                "graph.edit_function_graph",
                {
                    "graph_id": graph_id,
                    "expected_revision": expected_revision,
                    "conflict_policy": conflict_policy,
                    "operation_id": op_id,
                    "node_id": node_id,
                    "param_id": param_id,
                    "expression_ast": expression_ast,
                },
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_manage_presets(
        action: Literal["list", "create", "delete"],
        graph_id: Optional[str] = None,
        label: Optional[str] = None,
        inputs: Optional[dict[str, Any]] = None,
        expected_revision: Optional[str] = None,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """List, create, or delete SDSBSCompGraphPreset parameter presets for exposed graph inputs.

        action='create' and 'delete' are write operations requiring graph_id and expected_revision;
        refuses overwriting an existing preset of the same label.
        """
        payload: dict[str, Any] = {
            "action": action,
            "conflict_policy": conflict_policy,
        }
        if graph_id is not None:
            payload["graph_id"] = graph_id
        if label is not None:
            payload["label"] = label
        if inputs is not None:
            payload["inputs"] = inputs
        if expected_revision is not None:
            payload["expected_revision"] = expected_revision
        if action in ("create", "delete"):
            payload["operation_id"] = ensure_operation_id(operation_id, "preset")
        return run_bridge_tool(
            lambda: client.call("graph.manage_presets", payload, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_undo_redo(
        action: Literal["undo", "redo"],
        steps: int = 1,
        confirm_user_consent: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> CallToolResult:
        """Invoke Designer undo/redo ONLY when verified supported by host capabilities and explicitly confirmed by user.

        Returns UNSUPPORTED_CAPABILITY on hosts where programmatic history rollback is unverified.
        """
        op_id = ensure_operation_id(operation_id, "undo_redo")
        return run_bridge_tool(
            lambda: client.call(
                "graph.undo_redo",
                {
                    "action": action,
                    "steps": steps,
                    "confirm_user_consent": confirm_user_consent,
                    "operation_id": op_id,
                },
                instance_id=instance_id,
            )
        )
