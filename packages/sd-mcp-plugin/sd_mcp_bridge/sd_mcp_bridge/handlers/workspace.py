from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ..protocol import BridgeRPCError, ErrorCode
from ..revisions import (
    HandleRegistry,
    compute_graph_revision,
    compute_package_revision,
    verify_expected_revision,
)
from ..sd_env import SDEnv, validate_workspace_path
from ..sd_value_codec import SDValueCodec
from ..sdk_errors import SDK_ERRORS

PBR_METALLIC_ROUGHNESS_OUTPUTS = [
    ("baseColor", "Base Color", "sRGB"),
    ("normal", "Normal", ""),
    ("roughness", "Roughness", ""),
    ("metallic", "Metallic", ""),
    ("height", "Height", ""),
    ("ambientOcclusion", "Ambient Occlusion", ""),
]


def _setup_pbr_outputs_on_graph(graph: Any, env: SDEnv, codec: SDValueCodec) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    prop_cat = env.get_property_category()
    spacing_y = 192.0  # 2 * GraphGrid.sGetFirstLevelSize() (96.0)
    for idx, (usage_name, label, color_space) in enumerate(PBR_METALLIC_ROUGHNESS_OUTPUTS):
        out_node = graph.newNode("sbs::compositing::output")
        out_node.setPosition(env.make_float2(384.0, idx * spacing_y))

        id_prop = out_node.getPropertyFromId("identifier", prop_cat.Annotation)
        if id_prop is not None:
            out_node.setAnnotationPropertyValueFromId(
                "identifier", codec.json_to_sd_value(id_prop, usage_name)
            )
        label_prop = out_node.getPropertyFromId("label", prop_cat.Annotation)
        if label_prop is not None:
            out_node.setAnnotationPropertyValueFromId("label", codec.json_to_sd_value(label_prop, label))
        usages_prop = out_node.getPropertyFromId("usages", prop_cat.Annotation)
        if usages_prop is not None:
            # Matches 15.1.3 01_01_pbr_metallic_roughness.sbs where usage components are RGBA.
            usages_val = codec.json_to_sd_value(
                usages_prop,
                [{"name": usage_name, "components": "RGBA", "color_space": color_space}],
            )
            out_node.setAnnotationPropertyValueFromId("usages", usages_val)

        created.append(
            {
                "node_id": str(out_node.getIdentifier()),
                "usage": usage_name,
                "label": label,
            }
        )
    return created


class WorkspaceHandlers:
    def __init__(
        self,
        *,
        instance_id: str,
        env: SDEnv,
        handles: HandleRegistry,
        codec: SDValueCodec,
        permissions: Any = None,
    ) -> None:
        self.instance_id = instance_id
        self.env = env
        self.handles = handles
        self.codec = codec
        self.permissions = permissions

    def get_status(self, params: dict[str, Any]) -> dict[str, Any]:
        include_capabilities = bool(params.get("include_capabilities", True))
        ui_mgr = self.env.get_ui_mgr()
        active_graph = (
            ui_mgr.getCurrentGraph() if (ui_mgr is not None and hasattr(ui_mgr, "getCurrentGraph")) else None
        )
        active_graph_id: Optional[str] = None
        active_package_id: Optional[str] = None
        active_graph_identifier: Optional[str] = None
        if active_graph is not None and self.env.is_comp_graph(active_graph):
            active_graph_id = self.handles.get_graph_id(active_graph)
            active_graph_identifier = (
                str(active_graph.getIdentifier()) if hasattr(active_graph, "getIdentifier") else None
            )
            if hasattr(active_graph, "getPackage"):
                pkg = active_graph.getPackage()
                if pkg is not None:
                    active_package_id = self.handles.get_package_id(pkg)

        result: dict[str, Any] = {
            "connected": True,
            "instance_id": self.instance_id,
            "designer_version": self.env.get_designer_version(),
            "qt_binding": self.env.get_qt_binding(),
            "active_package_id": active_package_id,
            "active_graph_id": active_graph_id,
            "active_graph_identifier": active_graph_identifier,
            "open_user_packages_count": len(self.handles.iter_packages(include_system=False)),
            "permissions": {
                "allow_execute_python": bool(self.permissions.allow_execute_python)
                if self.permissions is not None
                else False,
                "allowed_roots": [str(r) for r in self.env.get_allowed_roots()],
            },
        }
        if include_capabilities:
            result["capabilities"] = self.env.probe_capabilities()
        return result

    def list_packages(self, params: dict[str, Any]) -> dict[str, Any]:
        include_system = bool(params.get("include_system", False))
        pkgs = self.handles.iter_packages(include_system=include_system)
        items: list[dict[str, Any]] = []
        for pkg in pkgs:
            pid = self.handles.get_package_id(pkg)
            pkg_rev = compute_package_revision(self.instance_id, pid, pkg, self.handles, self.env, self.codec)
            graphs_out = []
            for g in self.handles.iter_package_graphs(pkg):
                gid = self.handles.get_graph_id(g)
                graphs_out.append(
                    {
                        "graph_id": gid,
                        "identifier": str(g.getIdentifier()) if hasattr(g, "getIdentifier") else "",
                        "url": str(g.getUrl()) if hasattr(g, "getUrl") else "",
                    }
                )
            items.append(
                {
                    "package_id": pid,
                    "revision": pkg_rev,
                    "file_path": str(pkg.getFilePath()) if hasattr(pkg, "getFilePath") else "",
                    "is_modified": bool(pkg.isModified()) if hasattr(pkg, "isModified") else False,
                    "graphs": graphs_out,
                }
            )
        return {
            "instance_id": self.instance_id,
            "packages": items,
        }

    def create_package(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_name = params.get("graph_name")
        template = str(params.get("template") or "empty").strip().lower()
        if template not in ("empty", "pbr_metallic_roughness"):
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                f"Unsupported template {template!r}. Expected 'empty' or 'pbr_metallic_roughness'.",
            )

        pkg_mgr = self.env.get_package_mgr()
        pkg = pkg_mgr.newUserPackage()
        try:
            pid = self.handles.get_package_id(pkg)

            graph_id: Optional[str] = None
            graph_rev: Optional[str] = None
            output_nodes: list[dict[str, Any]] = []

            if graph_name is not None or template != "empty":
                gname = str(graph_name or "new_material").strip() or "new_material"
                with self.env.undo_group(f"MCP: Create Graph {gname}"):
                    graph = self.env.new_comp_graph(pkg)
                    graph.setIdentifier(gname)
                    # Designer 15.1 leaves the parent size at INT_MIN on new graphs.
                    graph.setDefaultParentSize(self.env.make_int2(1024, 1024))
                    if template == "pbr_metallic_roughness":
                        output_nodes = _setup_pbr_outputs_on_graph(graph, self.env, self.codec)
                graph_id = self.handles.get_graph_id(graph)
                graph_rev = compute_graph_revision(self.instance_id, graph_id, graph, self.env, self.codec)

            pkg_rev = compute_package_revision(self.instance_id, pid, pkg, self.handles, self.env, self.codec)
        except SDK_ERRORS as exc:
            try:
                pkg_mgr.unloadUserPackage(pkg)
            except SDK_ERRORS as cleanup:
                raise BridgeRPCError(
                    ErrorCode.RECOVERY_INCOMPLETE,
                    "RECOVERY_INCOMPLETE",
                    "Failed to dispose of new package after initialization error.",
                    data={"recovery": "partial", "reason": str(cleanup)},
                ) from exc
            raise
        return {
            "instance_id": self.instance_id,
            "package_id": pid,
            "package_revision": pkg_rev,
            "package_path": str(pkg.getFilePath()) if hasattr(pkg, "getFilePath") else "",
            "graph_id": graph_id,
            "revision": graph_rev,
            "output_nodes": output_nodes,
        }

    def save_package(self, params: dict[str, Any]) -> dict[str, Any]:
        package_id = params.get("package_id")
        mode = str(params.get("mode") or "save").strip().lower()
        file_path = params.get("file_path")
        expected_revision = params.get("expected_revision")
        conflict_policy = str(params.get("conflict_policy") or "strict")
        allow_overwrite = params.get("allow_overwrite", False)
        if type(allow_overwrite) is not bool or not package_id:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "Provide package_id and a boolean allow_overwrite flag.",
            )

        if mode not in ("save", "save_as", "copy"):
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                f"Invalid save mode {mode!r}. Expected 'save', 'save_as', or 'copy'.",
            )

        pid, pkg = self.handles.resolve_package(package_id)
        if self.handles.needs_review and any(
            self.handles.get_graph_id(g) in self.handles.needs_review
            for g in self.handles.iter_package_graphs(pkg)
        ):
            raise BridgeRPCError(
                ErrorCode.RECOVERY_INCOMPLETE,
                "RECOVERY_INCOMPLETE",
                "Inspect incompletely restored graphs before saving this package.",
            )
        current_pkg_rev = compute_package_revision(
            self.instance_id, pid, pkg, self.handles, self.env, self.codec
        )
        verify_expected_revision(
            current_pkg_rev,
            expected_revision,
            conflict_policy=conflict_policy,
            target_label="package",
        )

        pkg_mgr = self.env.get_package_mgr()
        existing_path = str(pkg.getFilePath() or "")

        if mode == "save":
            if not existing_path or file_path is not None:
                raise BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "Use save_as with a file_path for a new location.",
                )
            file_path = existing_path
        if not isinstance(file_path, str) or Path(file_path).suffix.lower() != ".sbs":
            raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "Expected a .sbs file path.")
        resolved = validate_workspace_path(
            file_path, allowed_roots=self.env.get_allowed_roots(), allow_overwrite=allow_overwrite
        )
        if resolved.suffix.lower() != ".sbs" or resolved.is_dir():
            raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid .sbs target.")
        if mode == "save":
            pkg_mgr.savePackage(pkg)
        else:
            if existing_path and Path(existing_path).resolve() == resolved:
                raise BridgeRPCError(
                    ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "Use save for the current package path."
                )
            save = (
                pkg_mgr.savePackageAs if mode == "save_as" else getattr(pkg_mgr, "saveCopyOfPackageAs", None)
            )
            if not save:
                raise BridgeRPCError(
                    ErrorCode.UNSUPPORTED_CAPABILITY,
                    "UNSUPPORTED_CAPABILITY",
                    "This host cannot save a copy.",
                )
            resolved.parent.mkdir(parents=True, exist_ok=True)
            save(pkg, str(resolved))
        saved_path = str(resolved)

        new_pkg_rev = compute_package_revision(self.instance_id, pid, pkg, self.handles, self.env, self.codec)
        return {
            "instance_id": self.instance_id,
            "package_id": pid,
            "mode": mode,
            "saved_path": saved_path,
            "package_path": str(pkg.getFilePath()) if hasattr(pkg, "getFilePath") else "",
            "revision": new_pkg_rev,
        }

    def get_selection(self, params: dict[str, Any], *, revision=None) -> dict[str, Any]:
        requested_graph_id = params.get("graph_id")
        explorer_id = params.get("explorer_id")

        ui_mgr = self.env.get_ui_mgr()
        if ui_mgr is None:
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "UI manager is unavailable in current Substance Designer session.",
            )

        active_graph = ui_mgr.getCurrentGraph() if hasattr(ui_mgr, "getCurrentGraph") else None
        active_graph_id = (
            self.handles.get_graph_id(active_graph)
            if (active_graph is not None and self.env.is_comp_graph(active_graph))
            else None
        )

        if active_graph_id is None:
            return {
                "instance_id": self.instance_id,
                "has_active_graph": False,
                "graph_id": None,
                "revision": None,
                "selected_node_ids": [],
                "selected_annotations": [],
                "note": "No active graph view in Substance Designer.",
            }

        if requested_graph_id is not None and requested_graph_id != active_graph_id:
            return {
                "instance_id": self.instance_id,
                "has_active_graph": True,
                "active_graph_matches": False,
                "requested_graph_id": requested_graph_id,
                "active_graph_id": active_graph_id,
                "selected_node_ids": [],
                "selected_annotations": [],
                "note": "Requested graph_id is not the currently active graph in the UI.",
            }

        selected_nodes = (
            list(ui_mgr.getCurrentGraphSelectedNodes() or [])
            if hasattr(ui_mgr, "getCurrentGraphSelectedNodes")
            else []
        )
        selected_node_ids = [str(n.getIdentifier()) for n in selected_nodes]

        selected_objs = (
            list(ui_mgr.getCurrentGraphSelectedObjects() or [])
            if hasattr(ui_mgr, "getCurrentGraphSelectedObjects")
            else []
        )
        selected_annotations = [
            {
                "annotation_id": self.handles.get_annotation_id(active_graph_id, obj),
                "type": type(obj).__name__,
                "title": obj.getTitle() if hasattr(obj, "getTitle") else None,
                "description": obj.getDescription() if hasattr(obj, "getDescription") else "",
            }
            for obj in selected_objs
        ]

        rev = revision or compute_graph_revision(
            self.instance_id, active_graph_id, active_graph, self.env, self.codec
        )

        result: dict[str, Any] = {
            "instance_id": self.instance_id,
            "has_active_graph": True,
            "active_graph_matches": True,
            "graph_id": active_graph_id,
            "revision": rev,
            "selected_node_ids": selected_node_ids,
            "selected_annotations": selected_annotations,
        }

        if explorer_id is not None and hasattr(ui_mgr, "getExplorerSelection"):
            exp_sel = list(ui_mgr.getExplorerSelection(int(explorer_id)) or [])
            result["explorer_selection"] = [
                {
                    "type": type(item).__name__,
                    "identifier": item.getIdentifier() if hasattr(item, "getIdentifier") else None,
                    "url": item.getUrl() if hasattr(item, "getUrl") else None,
                }
                for item in exp_sel
            ]

        return result

    def get_graph_summary(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        include_selection = bool(params.get("include_selection", False))

        gid, graph = self.handles.resolve_graph(graph_id)
        edges = []
        snapshots = []
        rev = compute_graph_revision(
            self.instance_id, gid, graph, self.env, self.codec, edges_out=edges, summary_nodes=snapshots
        )
        prop_cat = self.env.get_property_category()

        nodes_out: list[dict[str, Any]] = []
        connections_out = [
            {"from_node": src, "from_pin": out, "to_node": dst, "to_pin": pin} for src, out, dst, pin in edges
        ]
        outputs_out: list[dict[str, Any]] = []

        for nid, def_id, def_label, pos, ref_url, ann_values in snapshots:
            label = str(ann_values.get("label") or def_label)
            out_identifier = ann_values.get("identifier")
            usages = ann_values.get("usages")
            pos_list = [round(axis, 2) for axis in pos]
            node_entry: dict[str, Any] = {
                "node_id": nid,
                "definition_id": def_id,
                "label": label,
                "position": pos_list,
            }
            if ref_url:
                node_entry["referenced_resource"] = ref_url
            if out_identifier:
                node_entry["output_identifier"] = out_identifier
            if usages is not None:
                node_entry["usages"] = usages
            nodes_out.append(node_entry)

            if def_id == "sbs::compositing::output":
                outputs_out.append(
                    {
                        "node_id": nid,
                        "identifier": out_identifier or nid,
                        "label": label,
                        "usages": usages or [],
                    }
                )

        annotations_out: list[dict[str, Any]] = []
        if hasattr(graph, "getGraphObjects"):
            for obj in list(graph.getGraphObjects() or []):
                pos = obj.getPosition() if hasattr(obj, "getPosition") else None
                entry: dict[str, Any] = {
                    "annotation_id": self.handles.get_annotation_id(gid, obj),
                    "type": type(obj).__name__,
                    "position": [round(float(pos.x), 2), round(float(pos.y), 2)]
                    if pos is not None
                    else [0.0, 0.0],
                    "description": obj.getDescription() if hasattr(obj, "getDescription") else "",
                }
                if hasattr(obj, "getTitle"):
                    entry["title"] = obj.getTitle()
                if hasattr(obj, "getSize"):
                    sz = obj.getSize()
                    entry["size"] = [round(float(sz.x), 2), round(float(sz.y), 2)]
                if hasattr(obj, "getColor"):
                    entry["color"] = self.codec.sd_value_to_json(obj.getColor())
                annotations_out.append(entry)

        exposed_inputs: list[dict[str, Any]] = []
        for prop in list(graph.getProperties(prop_cat.Input) or []):
            pid = str(prop.getId())
            if pid.startswith("$"):
                continue
            exposed_inputs.append(
                {
                    "id": pid,
                    "label": prop.getLabel() if hasattr(prop, "getLabel") else pid,
                    "type": prop.getType().getId()
                    if (hasattr(prop, "getType") and prop.getType() is not None)
                    else "",
                }
            )

        summary: dict[str, Any] = {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "identifier": str(graph.getIdentifier()) if hasattr(graph, "getIdentifier") else "",
            "revision": rev,
            "nodes": nodes_out,
            "connections": connections_out,
            "annotations": annotations_out,
            "outputs": outputs_out,
            "exposed_inputs": exposed_inputs,
        }

        if params.get("lookdev"):
            from .material import inventory
            summary["lookdev"] = inventory(outputs_out, connections_out)

        if include_selection:
            summary["selection"] = self.get_selection({"graph_id": gid}, revision=rev)

        if gid in self.handles.needs_review:
            summary["warnings"] = [
                "Previous edit was not fully restored. Inspect this state before continuing."
            ]
            if not params.get("internal_preflight"):
                self.handles.needs_review.discard(gid)
        return summary
