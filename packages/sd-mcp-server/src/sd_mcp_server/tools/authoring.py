from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Optional

from mcp.types import CallToolResult

from ..catalog import NodeCatalog
from ..catalog.atomic_nodes import atomic_params, canonical_uri
from ..dsl import compile_batch_plan
from ..knowledge.hints import composition
from ..knowledge.plan import plan_material
from ..layout import (
    DEFAULT_NODE_HEIGHT,
    DEFAULT_NODE_WIDTH,
    LayoutCycleError,
    compute_dag_layout,
    compute_frame_bbox,
)
from ..protocol import BridgeRPCError, ErrorCode
from ..recipes.compose import compose_recipes
from ..recipes.library import prepare_recipe
from ..rpc_client import BridgeClientManager
from .atomic_edits import edit_existing
from .common import ensure_operation_id, error_result, ok_result, run_bridge_tool


def register_authoring_tools(
    mcp: Any,
    client: BridgeClientManager,
    catalog: NodeCatalog,
) -> None:
    @mcp.tool()
    def sd_create_package(
        graph_name: Optional[str] = None,
        template: Literal["empty", "pbr_metallic_roughness"] = "empty",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> CallToolResult:
        """Create a new in-memory .sbs package and optionally an initial compositing graph.

        Write operation (in-memory only; does not write to disk). Returns package_id,
        package_revision, and optional graph_id + revision.
        """
        op_id = ensure_operation_id(operation_id, "create_pkg")
        params: dict[str, Any] = {
            "template": template,
            "operation_id": op_id,
        }
        if graph_name is not None:
            params["graph_name"] = graph_name
        return run_bridge_tool(
            lambda: client.call("workspace.create_package", params, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_open_package(
        file_path: str,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> CallToolResult:
        """Open an existing .sbs package from disk within allowed workspace roots.

        Reuses the package if already open. Returns package_id, revision, and child graph IDs.
        """
        op_id = ensure_operation_id(operation_id, "open_pkg")
        return run_bridge_tool(
            lambda: client.call(
                "workspace.open_package",
                {"file_path": file_path, "operation_id": op_id},
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_create_graph(
        package_id: str,
        name: str,
        expected_revision: str,
        template: Literal["empty", "pbr_metallic_roughness"] = "empty",
        output_size: int = 1024,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Create a new Substance Compositing Graph inside an open user package.

        Write operation. Requires package expected_revision from sd_list_packages.
        """
        op_id = ensure_operation_id(operation_id, "create_graph")
        return run_bridge_tool(
            lambda: client.call(
                "workspace.create_graph",
                {
                    "package_id": package_id,
                    "name": name,
                    "template": template,
                    "output_size": output_size,
                    "expected_revision": expected_revision,
                    "conflict_policy": conflict_policy,
                    "operation_id": op_id,
                },
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_close_home_screen(check_only: bool = False, instance_id: Optional[str] = None) -> CallToolResult:
        """Dismiss Designer Home without changing startup preferences. Use check_only to inspect. A missing button does not prove the editor is visible. Requires bridge 0.5.2+."""
        return run_bridge_tool(lambda: client.call(
            "workspace.close_home_screen", {"check_only": check_only}, instance_id=instance_id
        ))

    @mcp.tool()
    def sd_open_graph(
        graph_id: str,
        focus_node_id: Optional[str] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Open a compositing graph in Designer's Graph Editor and optionally focus a specific node.

        UI navigation operation (requires Designer 14.0+ openResourceInEditor). Does not guarantee
        3D View material binding unless Designer's 'View outputs in 3D view when opening a graph'
        preference is enabled.
        """
        params: dict[str, Any] = {"graph_id": graph_id}
        if focus_node_id is not None:
            params["focus_node_id"] = focus_node_id
        return run_bridge_tool(lambda: client.call("workspace.open_graph", params, instance_id=instance_id))

    @mcp.tool()
    def sd_refresh_node_catalog(
        extra_dirs: Optional[list[str]] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Scan Substance Designer's builtin packages directory and optional extra .sbs directories into the local node catalog.

        Runs XML parsing safely inside the MCP Server process without blocking Designer's UI thread.
        """
        roots: dict[str, Path] = {}
        designer_version = "unknown"
        try:
            info = client.call("catalog.get_roots", {}, instance_id=instance_id)
            designer_version = str(info.get("designer_version", "unknown"))
            for alias, path_str in (info.get("roots") or {}).items():
                roots[str(alias)] = Path(path_str)
        except BridgeRPCError as err:
            if not extra_dirs:
                return error_result(err)

        for idx, raw_dir in enumerate(extra_dirs or []):
            p = Path(raw_dir).expanduser().resolve()
            if not p.is_dir():
                return error_result(
                    BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "INVALID_PARAMS",
                        f"extra_dirs entry is not a directory: {raw_dir!r}",
                    )
                )
            roots[f"user_{idx}"] = p

        summary = catalog.refresh(roots, designer_version=designer_version)
        return ok_result(summary)

    @mcp.tool()
    def sd_create_node(
        type_uri: str,
        expected_revision: str,
        graph_id: str,
        position: Optional[list[float]] = None,
        params: Optional[dict[str, Any]] = None,
        annotations: Optional[dict[str, Any]] = None,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Create an atomic node ('sbs::compositing::*') or builtin library node ('library://builtin/<pkg.sbs>#<graph>').

        Write operation wrapped in UndoGroup with explicit failure compensation.
        Requires explicit graph_id and expected_revision from sd_get_graph_summary.
        """
        op_id = ensure_operation_id(operation_id, "create_node")
        type_uri = canonical_uri(type_uri)
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "type_uri": type_uri,
            "expected_revision": expected_revision,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
        }
        if position is not None:
            payload["position"] = position
        if params is not None:
            try:
                payload["params"] = atomic_params(type_uri, params)
            except ValueError as exc:
                return error_result(BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", str(exc)))
        if annotations is not None:
            payload["annotations"] = annotations
        return run_bridge_tool(lambda: client.call("graph.create_node", payload, instance_id=instance_id))

    @mcp.tool()
    def sd_delete_nodes(
        node_ids: list[str],
        graph_id: str,
        expected_revision: str,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Delete one or more nodes (and their incident edges) from a compositing graph.

        Write operation inside UndoGroup. Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "delete_nodes")
        return run_bridge_tool(
            lambda: client.call(
                "graph.delete_nodes",
                {
                    "graph_id": graph_id,
                    "node_ids": node_ids,
                    "expected_revision": expected_revision,
                    "conflict_policy": conflict_policy,
                    "operation_id": op_id,
                },
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_connect_nodes(
        connections: list[dict[str, Any]],
        expected_revision: str,
        graph_id: str,
        replace: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Connect node pins in a compositing graph.

        Each connection item requires {from_node, to_node, to_pin} and optional from_pin.
        Set replace=true to replace an existing connection on a target input pin.
        Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "connect")
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "connections": connections,
            "expected_revision": expected_revision,
            "replace": replace,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
        }
        return run_bridge_tool(lambda: edit_existing(client, "graph.connect_nodes", payload, instance_id))

    @mcp.tool()
    def sd_disconnect_nodes(
        connections: list[dict[str, Any]],
        expected_revision: str,
        graph_id: str,
        mode: Literal["single", "all"] = "single",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Disconnect node edges safely.

        Default mode='single' disconnects only exact 4-tuple edges
        {from_node, from_pin, to_node, to_pin} via SDConnection.disconnect(), preserving
        all other fan-out connections. Explicit mode='all' clears an entire pin using
        {node_id, pin_id, direction: 'input'|'output'}. Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "disconnect")
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "mode": mode,
            "connections": connections,
            "expected_revision": expected_revision,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
        }
        return run_bridge_tool(
            lambda: edit_existing(client, "graph.disconnect_nodes", payload, instance_id)
        )

    @mcp.tool()
    def sd_set_node_parameters(
        updates: list[dict[str, Any]],
        expected_revision: str,
        graph_id: str,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Batch-update node input parameters, inheritance methods, and annotations (e.g. Output usages/label).

        Each item in updates has {node_id, params?, inheritance?, annotations?}.
        Rejects function-only properties and refuses silently overwriting existing property function graphs.
        Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "set_params")
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "updates": updates,
            "expected_revision": expected_revision,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
        }
        return run_bridge_tool(
            lambda: edit_existing(client, "graph.set_node_parameters", payload, instance_id)
        )

    @mcp.tool()
    def sd_build_graph_batch(
        graph_id: str,
        expected_revision: str,
        nodes: list[dict[str, Any]],
        connections: Optional[list[dict[str, Any]]] = None,
        dry_run: bool = True,
        frame: Optional[dict[str, Any]] = None,
        comments: Optional[list[dict[str, Any]]] = None,
        auto_layout: bool = True,
        auto_convert_channels: bool = False,
        undo_label: str = "MCP: Build Graph Batch",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Validate (dry_run=True default) or commit (dry_run=False) a declarative multi-node subgraph in one UndoGroup.

        dry_run=True is strictly read-only: checks refs, catalog schemas, pin types, cycles, occupied
        inputs, and resolution budgets without mutating Designer or loading user packages.
        When dry_run=False, submits the compiled plan with strict expected_revision verification and
        attempts compensation on failure. Review any partial recovery before retrying.
        """
        return _batch(
            graph_id, expected_revision, nodes, connections=connections, dry_run=dry_run,
            frame=frame, comments=comments, auto_layout=auto_layout, auto_convert_channels=auto_convert_channels,
            undo_label=undo_label, instance_id=instance_id, operation_id=operation_id, conflict_policy=conflict_policy,
        )

    @mcp.tool()
    def sd_apply_recipe(
        recipe_id: str,
        graph_id: str,
        expected_revision: str,
        overrides: Optional[dict[str, Any]] = None,
        dry_run: bool = True,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        base: Optional[str] = None,
        strength: float = 1.0,
        color: Optional[list[float]] = None,
        color_space: str = "raw",
        normal_y: str = "directx",
        output_nodes: dict[str, str] | list[dict[str, Any]] | None = None,
        required_channels: Optional[list[str]] = None,
    ) -> CallToolResult:
        """Preflight one recipe, material.* or assembly.* ID. For material plans pass sd_plan_material options directly, including output_nodes and per-alias overrides. Single recipes use ref.param overrides. Commit with dry_run=false and a unique operation_id."""
        try:
            if recipe_id.startswith(("material.", "assembly.")):
                plan = plan_material(
                    recipe_id,
                    base=base,
                    overrides=overrides,
                    strength=strength,
                    color=color,
                    color_space=color_space,
                    normal_y=normal_y,
                    output_nodes=output_nodes,
                    required_channels=required_channels,
                    detail="full",
                )
                if plan["unsupported"]:
                    return error_result(
                        BridgeRPCError(
                            ErrorCode.UNSUPPORTED_CAPABILITY,
                            "UNSUPPORTED_CAPABILITY",
                            "Required channels unavailable in this assembly.",
                            data={"plan": plan},
                        )
                    )
                dsl = plan.pop("build_args")
                dsl.pop("dry_run")
                recipe = {
                    "id": recipe_id,
                    "outputs": plan["outputs"],
                    "batch_dsl": dsl,
                    "plan": {
                        k: plan[k]
                        for k in (
                            "parts",
                            "links",
                            "unbound",
                            "limitations",
                            "review_pages",
                            "warnings",
                        )
                        if k in plan
                    },
                }
            else:
                if (
                    base is not None
                    or strength != 1
                    or color is not None
                    or color_space != "raw"
                    or normal_y != "directx"
                    or output_nodes is not None
                    or required_channels is not None
                ):
                    raise ValueError(
                        "Material options require a material.* or assembly.* ID."
                    )
                recipe = prepare_recipe(recipe_id, overrides)
        except ValueError as exc:
            return error_result(
                BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", str(exc))
            )
        except BridgeRPCError as err:
            return error_result(err)
        return _batch(
            graph_id,
            expected_revision,
            **recipe["batch_dsl"],
            dry_run=dry_run,
            instance_id=instance_id,
            operation_id=operation_id,
            recipe=recipe,
        )

    @mcp.tool()
    def sd_compose_recipes(
        recipes: list[str | dict[str, Any]],
        graph_id: str,
        expected_revision: str,
        links: Optional[dict[str, str]] = None,
        auto_wire: bool = True,
        dry_run: bool = True,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> CallToolResult:
        """Combine 2-8 ordered IDs or {recipe_id, alias, overrides} into one batch. Auto-wire matching inputs from earlier parts. Resolve ambiguity with links={"r2.height":"r1.height"}. Preflight before commit."""
        try:
            recipe = compose_recipes(recipes, links, auto_wire)
        except BridgeRPCError as err:
            return error_result(err)
        return _batch(
            graph_id, expected_revision, **recipe["batch_dsl"], dry_run=dry_run,
            instance_id=instance_id, operation_id=operation_id, recipe=recipe,
        )

    def _batch(
        graph_id: str,
        expected_revision: str,
        nodes: list[dict[str, Any]],
        connections: Optional[list[dict[str, Any]]] = None,
        dry_run: bool = True,
        frame: Optional[dict[str, Any]] = None,
        comments: Optional[list[dict[str, Any]]] = None,
        auto_layout: bool = True,
        auto_convert_channels: bool = False,
        undo_label: str = "MCP: Build Graph Batch",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
        recipe: Optional[dict[str, Any]] = None,
    ) -> CallToolResult:
        if not graph_id.strip() or not expected_revision.strip():
            return error_result(BridgeRPCError(
                ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "Explicit graph_id and expected_revision required."
            ))
        try:
            summary = client.call(
                "workspace.get_graph_summary",
                {"graph_id": graph_id, "internal_preflight": True},
                instance_id=instance_id,
            )
            if summary.get("revision") != expected_revision:
                return error_result(
                    BridgeRPCError(
                        ErrorCode.STALE_TARGET,
                        "STALE_TARGET",
                        f"Revision mismatch before batch compilation: expected '{expected_revision}', actual '{summary.get('revision')}'.",
                        data={
                            "expected_revision": expected_revision,
                            "current_revision": summary.get("revision"),
                            "recovery": "not_started",
                        },
                    )
                )

            measured_bboxes = {}
            if auto_layout:
                try:
                    bb_res = client.call(
                        "graph.get_node_bboxes",
                        {"graph_id": graph_id},
                        instance_id=instance_id,
                    )
                    measured_bboxes = bb_res.get("bboxes") or {}
                except BridgeRPCError:
                    measured_bboxes = {}

            compiled = compile_batch_plan(
                nodes=nodes,
                connections=list(connections or []),
                graph_summary=summary,
                catalog=catalog,
                frame=frame,
                comments=comments,
                auto_layout=auto_layout,
                auto_convert_channels=auto_convert_channels,
                undo_label=undo_label,
                measured_bboxes=measured_bboxes,
            )

            if recipe and compiled["unverified_items"]:
                compiled["valid"] = False
                compiled["conflicts"].append("Refresh the builtin node catalog before applying this recipe.")

            if dry_run:
                report = {k: v for k, v in compiled.items() if k != "compiled_payload"}
                report["dry_run"] = True
                if recipe:
                    report["recipe_id"] = recipe["id"]
                    if "plan" in recipe:
                        report.update(plan=recipe["plan"], outputs=recipe["outputs"])
                    if "parts" in recipe:
                        report.update(parts=recipe["parts"], links=recipe["links"], outputs=recipe["outputs"])
                        connected = {
                            endpoint.split(".", 1)[0]
                            for pair in recipe["links"].items()
                            for endpoint in pair
                        }
                        isolated = [alias for alias in recipe["parts"] if alias not in connected]
                        if isolated:
                            report["warnings"].append("Independent recipe parts: " + ", ".join(isolated))
                        composition(report, recipe, isolated)
                return ok_result(report)

            if not compiled["valid"] or compiled["compiled_payload"] is None:
                return error_result(
                    BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "BATCH_VALIDATION_FAILED",
                        "Batch plan failed preflight validation; fix blocking conflicts before committing.",
                        data={
                            "conflicts": compiled["conflicts"],
                            "warnings": compiled["warnings"],
                            "unverified_items": compiled["unverified_items"],
                            "recovery": "not_started",
                            "rolled_back": False,
                        },
                    )
                )

            op_id = ensure_operation_id(operation_id, "build_batch")
            rpc_payload = dict(compiled["compiled_payload"])
            rpc_payload["expected_revision"] = expected_revision
            rpc_payload["conflict_policy"] = conflict_policy
            rpc_payload["operation_id"] = op_id

            commit_res = client.call("graph.build_batch", rpc_payload, instance_id=instance_id)
            commit_res["dry_run"] = False
            commit_res["planned_conversions"] = compiled["planned_conversions"]
            commit_res["warnings"] = list(commit_res.get("warnings", [])) + compiled["warnings"]
            commit_res["layout_size_source"] = compiled["layout_size_source"]
            if recipe:
                commit_res["recipe_id"] = recipe["id"]
                if "plan" in recipe:
                    commit_res["plan"] = recipe["plan"]
                if "parts" in recipe:
                    commit_res.update(parts=recipe["parts"], links=recipe["links"])
                created = commit_res["created_nodes"]
                commit_res["outputs"] = {
                    usage: f"existing:{created[ref]}.{pin}"
                    for usage, endpoint in recipe["outputs"].items()
                    for ref, pin in [endpoint.split(".", 1)]
                }
            return ok_result(commit_res)
        except BridgeRPCError as err:
            return error_result(err)

    @mcp.tool()
    def sd_auto_layout_graph(
        graph_id: str,
        expected_revision: str,
        node_ids: Optional[list[str]] = None,
        spacing_x: float = 260.0,
        spacing_y: float = 220.0,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Run Sugiyama left-to-right DAG topological layout on all or selected nodes in a graph.

        Uses measured Graph View bounding boxes when available, aligns Output nodes on the right,
        avoids overlapping unselected nodes, and updates positions inside a single UndoGroup.
        """
        try:
            summary = client.call(
                "workspace.get_graph_summary",
                {"graph_id": graph_id, "internal_preflight": True},
                instance_id=instance_id,
            )
            if summary.get("revision") != expected_revision:
                return error_result(
                    BridgeRPCError(
                        ErrorCode.STALE_TARGET,
                        "STALE_TARGET",
                        f"Revision mismatch: expected '{expected_revision}', actual '{summary.get('revision')}'.",
                        data={"current_revision": summary.get("revision"), "recovery": "not_started"},
                    )
                )

            all_nodes = summary.get("nodes", [])
            available = {str(n["node_id"]) for n in all_nodes}
            target_set = available if node_ids is None else set(node_ids)
            if not target_set or not target_set <= available:
                return error_result(
                    BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "INVALID_PARAMS",
                        "Layout requires a non-empty selection of existing node IDs.",
                    )
                )
            if not (0 < spacing_x <= 1e6 and 0 < spacing_y <= 1e6):
                return error_result(
                    BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "INVALID_PARAMS",
                        "Layout spacing must be positive and finite.",
                    )
                )

            measured_bboxes: dict[str, list[float]] = {}
            try:
                bb_res = client.call(
                    "graph.get_node_bboxes",
                    {"graph_id": graph_id},
                    instance_id=instance_id,
                )
                measured_bboxes = bb_res.get("bboxes") or {}
            except BridgeRPCError:
                measured_bboxes = {}

            obstacles: list[tuple[float, float, float, float]] = []
            layout_nodes: list[dict[str, Any]] = []
            for n in all_nodes:
                nid = str(n["node_id"])
                if nid not in target_set:
                    if nid in measured_bboxes and len(measured_bboxes[nid]) == 4:
                        obstacles.append(tuple(float(v) for v in measured_bboxes[nid]))  # type: ignore[arg-type]
                    else:
                        p = n.get("position") or [0.0, 0.0]
                        obstacles.append((float(p[0]), float(p[1]), DEFAULT_NODE_WIDTH, DEFAULT_NODE_HEIGHT))
                    continue
                layout_nodes.append(
                    {
                        "id": nid,
                        "is_output": n.get("definition_id") == "sbs::compositing::output",
                    }
                )

            edges = [
                (str(c["from_node"]), str(c["to_node"]))
                for c in summary.get("connections", [])
                if str(c["from_node"]) in target_set and str(c["to_node"]) in target_set
            ]

            try:
                layout_res = compute_dag_layout(
                    layout_nodes,
                    edges,
                    measured_bboxes=measured_bboxes,
                    fixed_obstacles=obstacles,
                    spacing_x=spacing_x,
                    spacing_y=spacing_y,
                )
            except LayoutCycleError as exc:
                return error_result(BridgeRPCError(ErrorCode.INVALID_PARAMS, "CYCLE_DETECTED", str(exc)))

            op_id = ensure_operation_id(operation_id, "auto_layout")
            # Designer frames have no membership list. Only refit frames whose
            # original contents are fully included in this layout operation.
            frame_updates = []
            for obj in summary.get("annotations", []):
                if "size" not in obj or not obj["type"].endswith("Frame"):
                    continue
                x, y = obj["position"]
                width, height = obj["size"]
                members = {
                    n["node_id"]
                    for n in all_nodes
                    if x <= n["position"][0] < x + width and y <= n["position"][1] < y + height
                }
                if members and members <= target_set:
                    positions = {k: layout_res["positions"][k] for k in members}
                    pos, size = compute_frame_bbox(positions, layout_res["sizes"])
                    frame_updates.append(
                        {"annotation_id": obj["annotation_id"], "position": pos, "size": size}
                    )
            applied = client.call(
                "graph.apply_layout",
                {
                    "graph_id": graph_id,
                    "expected_revision": expected_revision,
                    "conflict_policy": conflict_policy,
                    "operation_id": op_id,
                    "positions": layout_res["positions"],
                    "frame_updates": frame_updates,
                },
                instance_id=instance_id,
            )
            applied["size_source"] = layout_res["size_source"]
            return ok_result(applied)
        except BridgeRPCError as err:
            return error_result(err)

    @mcp.tool()
    def sd_manage_annotations(
        graph_id: str,
        expected_revision: str,
        action: Literal["create_frame", "create_comment", "update", "delete"],
        annotation_id: Optional[str] = None,
        parent_node_id: Optional[str] = None,
        title: Optional[str] = None,
        text: Optional[str] = None,
        color: Optional[Any] = None,
        position: Optional[list[float]] = None,
        size: Optional[list[float]] = None,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Create, update, or delete Frames and Comments (free or node-attached) using session annotation_id handles.

        Write operation inside UndoGroup. Stale annotation handles after reopen/undo fail with STALE_TARGET.
        """
        op_id = ensure_operation_id(operation_id, "annotation")
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "expected_revision": expected_revision,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
            "action": action,
        }
        for key, val in (
            ("annotation_id", annotation_id),
            ("parent_node_id", parent_node_id),
            ("title", title),
            ("text", text),
            ("color", color),
            ("position", position),
            ("size", size),
        ):
            if val is not None:
                payload[key] = val
        return run_bridge_tool(
            lambda: client.call("graph.manage_annotations", payload, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_setup_pbr_outputs(
        graph_id: str,
        expected_revision: str,
        workflow: Literal["metallic_roughness", "specular_glossiness"] = "metallic_roughness",
        channels: Optional[list[str]] = None,
        normal_format: Literal["opengl", "directx"] = "directx",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Create or normalize standard PBR Output nodes with verified SDUsage and color space annotations.

        Write operation inside UndoGroup with compensation. Requires explicit graph_id and expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "pbr_outputs")
        payload: dict[str, Any] = {
            "graph_id": graph_id,
            "expected_revision": expected_revision,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
            "workflow": workflow,
            "normal_format": normal_format,
        }
        if channels is not None:
            payload["channels"] = channels
        return run_bridge_tool(
            lambda: client.call("graph.setup_pbr_outputs", payload, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_import_resource(
        package_id: str,
        file_path: str,
        expected_revision: str,
        kind: Literal["bitmap", "svg"] = "bitmap",
        embed_method: Literal["linked", "copied_and_linked", "binary_embedded"] = "linked",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Import an external bitmap or SVG file into an open .sbs package within allowed workspace roots.

        Write operation. Validates file extension, allowed roots, and rejects SVG files containing
        DOCTYPE/ENTITY or external URI references. Requires package expected_revision.
        """
        op_id = ensure_operation_id(operation_id, "import_res")
        return run_bridge_tool(
            lambda: client.call(
                "workspace.import_resource",
                {
                    "package_id": package_id,
                    "file_path": file_path,
                    "kind": kind,
                    "embed_method": embed_method,
                    "expected_revision": expected_revision,
                    "conflict_policy": conflict_policy,
                    "operation_id": op_id,
                },
                instance_id=instance_id,
            )
        )
