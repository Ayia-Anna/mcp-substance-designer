from __future__ import annotations

import math
from functools import partial
from graphlib import CycleError, TopologicalSorter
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
from ..sd_value_codec import (
    SDValueCodec,
    inheritance_to_name,
    normalize_inheritance_mode,
    parse_hex_color,
    parse_outputsize_spec,
)
from ..sdk_errors import SDK_ERRORS
from .nodes import (
    NodeHandlers,
    _connect,
    _find_connectable_input_prop,
    _find_output_pin_id,
    _get_node_or_error,
    _invalid,
    _resolve_library_resource,
)
from .workspace import PBR_METALLIC_ROUGHNESS_OUTPUTS, _setup_pbr_outputs_on_graph

PBR_SPECULAR_GLOSSINESS_OUTPUTS = [
    ("diffuse", "Diffuse", "sRGB"),
    ("normal", "Normal", ""),
    ("specular", "Specular", "sRGB"),
    ("glossiness", "Glossiness", ""),
    ("height", "Height", ""),
    ("ambientOcclusion", "Ambient Occlusion", ""),
]


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def _validate_geometry(spec):
    for key in ("position", "size"):
        pair = spec.get(key)
        if pair is not None and (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or any(
                type(v) not in (int, float) or not -1e9 <= v <= 1e9 or (key == "size" and v <= 0)
                for v in pair
            )
        ):
            raise _invalid(f"Invalid {key}: expected two finite coordinates and positive dimensions.")


def _make_color_rgba(env: SDEnv, raw: Any) -> Any:
    if isinstance(raw, str):
        r, g, b, a = parse_hex_color(raw)
    elif isinstance(raw, (list, tuple)) and len(raw) in (3, 4):
        vals = [float(x) for x in raw]
        r, g, b = vals[0], vals[1], vals[2]
        a = vals[3] if len(vals) == 4 else 1.0
    else:
        raise _invalid("color must be [r,g,b], [r,g,b,a], or #RRGGBB")
    if hasattr(env, "make_color_rgba"):
        return env.make_color_rgba(r, g, b, a)
    from sd.api.sdbasetypes import ColorRGBA

    return ColorRGBA(r, g, b, a)


def _new_frame(env: SDEnv, graph: Any) -> Any:
    if hasattr(env, "new_frame"):
        return env.new_frame(graph)
    from sd.api.sdgraphobjectframe import SDGraphObjectFrame

    return SDGraphObjectFrame.sNew(graph)


def _new_comment(env: SDEnv, graph: Any, parent_node: Any = None) -> Any:
    if hasattr(env, "new_comment"):
        return env.new_comment(graph, parent_node)
    from sd.api.sdgraphobjectcomment import SDGraphObjectComment

    if parent_node is not None:
        return SDGraphObjectComment.sNewAsChild(parent_node)
    return SDGraphObjectComment.sNew(graph)


class Phase2Handlers:
    """Phase 2 productivity handlers reusing Phase 1 guards, UndoGroup compensation, and revisions."""

    def __init__(
        self,
        *,
        instance_id: str,
        env: SDEnv,
        handles: HandleRegistry,
        codec: SDValueCodec,
        node_handlers: NodeHandlers,
    ) -> None:
        self.instance_id = instance_id
        self.env = env
        self.handles = handles
        self.codec = codec
        self.nodes = node_handlers

    # ------------------------------------------------------------------
    # Workspace / Graph Lifecycle
    # ------------------------------------------------------------------
    def open_package(self, params: dict[str, Any]) -> dict[str, Any]:
        file_path = params.get("file_path")
        if not isinstance(file_path, str) or Path(file_path).suffix.lower() != ".sbs":
            raise _invalid("open_package requires a .sbs file_path.")
        resolved = validate_workspace_path(
            file_path,
            allowed_roots=self.env.get_allowed_roots(),
            allow_overwrite=True,
            must_exist=True,
        )
        if resolved.suffix.lower() != ".sbs" or not resolved.is_file():
            raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid .sbs file.")

        pkg_mgr = self.env.get_package_mgr()
        pkg = None
        if hasattr(pkg_mgr, "getUserPackageFromFilePath"):
            pkg = pkg_mgr.getUserPackageFromFilePath(str(resolved))
        if pkg is None:
            for existing in self.handles.iter_packages(include_system=False):
                fp = existing.getFilePath() if hasattr(existing, "getFilePath") else ""
                if fp and Path(fp).resolve() == resolved:
                    pkg = existing
                    break
        already_open = pkg is not None
        if pkg is None:
            pkg = pkg_mgr.loadUserPackage(str(resolved), False, False)
        if pkg is None:
            raise BridgeRPCError(
                ErrorCode.INTERNAL_ERROR,
                "INTERNAL_ERROR",
                f"Designer failed to load package '{resolved}'.",
            )

        pid = self.handles.get_package_id(pkg)
        pkg_rev = compute_package_revision(self.instance_id, pid, pkg, self.handles, self.env, self.codec)
        graphs_out = [
            {
                "graph_id": self.handles.get_graph_id(g),
                "identifier": str(g.getIdentifier()) if hasattr(g, "getIdentifier") else "",
                "url": str(g.getUrl()) if hasattr(g, "getUrl") else "",
            }
            for g in self.handles.iter_package_graphs(pkg)
        ]
        return {
            "instance_id": self.instance_id,
            "package_id": pid,
            "revision": pkg_rev,
            "file_path": str(pkg.getFilePath()) if hasattr(pkg, "getFilePath") else str(resolved),
            "already_open": already_open,
            "graphs": graphs_out,
        }

    def create_graph(self, params: dict[str, Any]) -> dict[str, Any]:
        package_id = params.get("package_id")
        name = params.get("name")
        template = str(params.get("template") or "empty").strip().lower()
        output_size = params.get("output_size", 1024)
        expected_revision = params.get("expected_revision")
        conflict_policy = str(params.get("conflict_policy") or "strict")

        if not isinstance(package_id, str) or not package_id:
            raise _invalid("create_graph requires an explicit package_id.")
        if not isinstance(name, str) or not name.strip():
            raise _invalid("create_graph requires a non-empty graph name.")
        if template not in ("empty", "pbr_metallic_roughness"):
            raise _invalid("template must be 'empty' or 'pbr_metallic_roughness'.")
        if type(output_size) is not int or not _is_power_of_two(output_size) or output_size > 4096:
            raise _invalid("output_size must be a power-of-2 integer <= 4096.")

        pid, pkg = self.handles.resolve_package(package_id)
        before_pkg_rev = compute_package_revision(
            self.instance_id, pid, pkg, self.handles, self.env, self.codec
        )
        verify_expected_revision(
            before_pkg_rev,
            expected_revision,
            conflict_policy=conflict_policy,
            target_label="package",
        )

        # Reject duplicate graph identifier within same package.
        clean_name = name.strip()
        for existing in self.handles.iter_package_graphs(pkg):
            if str(existing.getIdentifier()) == clean_name:
                raise _invalid(f"Graph '{clean_name}' already exists in package '{pid}'.")

        graph = None
        output_nodes: list[dict[str, Any]] = []
        try:
            with self.env.undo_group(f"MCP: Create Graph {clean_name}"):
                graph = self.env.new_comp_graph(pkg)
                graph.setIdentifier(clean_name)
                graph.setDefaultParentSize(self.env.make_int2(output_size, output_size))
                if template == "pbr_metallic_roughness":
                    output_nodes = _setup_pbr_outputs_on_graph(graph, self.env, self.codec)
        except SDK_ERRORS as exc:
            if graph is not None and hasattr(graph, "delete"):
                try:
                    graph.delete()
                except SDK_ERRORS:
                    pass
            raise BridgeRPCError(
                ErrorCode.INTERNAL_ERROR,
                "INTERNAL_ERROR",
                f"Failed to create graph '{clean_name}': {exc}",
            ) from exc

        gid = self.handles.get_graph_id(graph)
        grev = compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec)
        new_pkg_rev = compute_package_revision(self.instance_id, pid, pkg, self.handles, self.env, self.codec)
        return {
            "instance_id": self.instance_id,
            "package_id": pid,
            "package_revision": new_pkg_rev,
            "graph_id": gid,
            "identifier": clean_name,
            "revision": grev,
            "output_size": output_size,
            "output_nodes": output_nodes,
        }

    def open_graph(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        focus_node_id = params.get("focus_node_id")
        if not isinstance(graph_id, str) or not graph_id:
            raise _invalid("open_graph requires an explicit graph_id.")

        gid, graph = self.handles.resolve_graph(graph_id)
        app = self.env.get_app()
        raw_ui = app.getUIMgr() if hasattr(app, "getUIMgr") else self.env.get_ui_mgr()
        if raw_ui is None or not hasattr(raw_ui, "openResourceInEditor"):
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "Host Designer version does not expose SDUIMgr.openResourceInEditor (requires Designer 14.0+).",
                data={"suggestion": "Open the graph manually in Designer's Explorer panel."},
            )

        node = _get_node_or_error(graph, str(focus_node_id)) if focus_node_id is not None else None
        raw_ui.openResourceInEditor(graph)

        focused = False
        view_id: Optional[int] = None
        if hasattr(raw_ui, "getGraphViewIDCount") and hasattr(raw_ui, "getGraphViewIDAt"):
            count = int(raw_ui.getGraphViewIDCount())
            for idx in range(count):
                vid = int(raw_ui.getGraphViewIDAt(idx))
                if hasattr(raw_ui, "getGraphFromGraphViewID"):
                    vg = raw_ui.getGraphFromGraphViewID(vid)
                    if vg is not None and self.env.is_comp_graph(vg) and self.handles.get_graph_id(vg) == gid:
                        view_id = vid
                        break

        if node is not None:
            if view_id is not None and hasattr(raw_ui, "focusGraphNode"):
                raw_ui.focusGraphNode(view_id, node)
                focused = True

        return {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "opened": True,
            "graph_view_id": view_id,
            "focused_node": str(focus_node_id) if focused else None,
            "three_d_binding": "unverified",
            "note": (
                "Opening a graph in the editor does not guarantee the 3D View switched to it. "
                "Verify Edit -> Preferences -> Graph -> 'View outputs in 3D view when opening a graph'."
            ),
        }

    def set_graph_properties(self, params: dict[str, Any]) -> dict[str, Any]:
        gid, graph, before = self.nodes._target(params)
        default_parent_size = params.get("default_parent_size")
        graph_type = params.get("graph_type")
        props_in = params.get("properties") or {}
        metadata = params.get("metadata") or {}

        if not isinstance(props_in, dict) or not isinstance(metadata, dict):
            raise _invalid("properties and metadata must be objects.")

        new_parent_pair: Optional[tuple[int, int]] = None
        if default_parent_size is not None:
            if isinstance(default_parent_size, int):
                w, h = default_parent_size, default_parent_size
            elif isinstance(default_parent_size, (list, tuple)) and len(default_parent_size) == 2:
                w, h = default_parent_size[0], default_parent_size[1]
            else:
                raise _invalid("default_parent_size must be an integer or [width, height].")
            if (
                type(w) is not int
                or type(h) is not int
                or not (_is_power_of_two(w) and _is_power_of_two(h))
                or w > 4096
                or h > 4096
            ):
                raise _invalid("default_parent_size axes must be powers of 2 <= 4096.")
            new_parent_pair = (w, h)

        if graph_type is not None:
            if not isinstance(graph_type, str) or not graph_type.strip():
                raise _invalid("graph_type must be a non-empty string.")
            if hasattr(graph, "getSupportedGraphTypeCount") and hasattr(graph, "getSupportedGraphTypeAt"):
                supported = [
                    str(graph.getSupportedGraphTypeAt(i))
                    for i in range(int(graph.getSupportedGraphTypeCount()))
                ]
                if supported and graph_type not in supported:
                    raise _invalid(f"Unsupported graph_type {graph_type!r}. Supported: {supported}")

        cat = self.env.get_property_category()
        updated: dict[str, Any] = {}

        with self.nodes._edit("MCP: Set Graph Properties", gid, graph, before) as inverse:
            if new_parent_pair is not None:
                old_ps = graph.getDefaultParentSize()
                if old_ps is not None:
                    inverse.append(
                        partial(graph.setDefaultParentSize, self.env.make_int2(int(old_ps.x), int(old_ps.y)))
                    )
                graph.setDefaultParentSize(self.env.make_int2(*new_parent_pair))
                read_ps = graph.getDefaultParentSize()
                updated["default_parent_size"] = [int(read_ps.x), int(read_ps.y)]

            if graph_type is not None:
                if not hasattr(graph, "setGraphType"):
                    raise BridgeRPCError(
                        ErrorCode.UNSUPPORTED_CAPABILITY,
                        "UNSUPPORTED_CAPABILITY",
                        "Host Designer does not support setGraphType.",
                    )
                old_gt = graph.getGraphType() if hasattr(graph, "getGraphType") else None
                if old_gt is not None:
                    inverse.append(partial(graph.setGraphType, old_gt))
                graph.setGraphType(graph_type)
                updated["graph_type"] = graph.getGraphType() if hasattr(graph, "getGraphType") else graph_type

            if props_in:
                updated_props: dict[str, Any] = {}
                cur_ps = graph.getDefaultParentSize()
                ps_tuple = (int(cur_ps.x), int(cur_ps.y)) if cur_ps is not None else None
                for pid, raw_val in props_in.items():
                    prop = graph.getPropertyFromId(pid, cat.Input)
                    if prop is None:
                        raise BridgeRPCError(
                            ErrorCode.PROPERTY_NOT_FOUND,
                            "PROPERTY_NOT_FOUND",
                            f"Graph input property '{pid}' not found.",
                        )
                    old_val = graph.getPropertyValue(prop)
                    if old_val is not None:
                        inverse.append(partial(graph.setInputPropertyValueFromId, pid, old_val))
                    if pid == "$outputsize":
                        mode_name, log2_pair = parse_outputsize_spec(raw_val, parent_size=ps_tuple)
                        inh_enum = normalize_inheritance_mode(self.env, mode_name)
                        if hasattr(graph, "getPropertyInheritanceMethod") and hasattr(
                            graph, "setPropertyInheritanceMethod"
                        ):
                            old_inh = graph.getPropertyInheritanceMethod(prop)
                            if old_inh is not None:
                                inverse.append(partial(graph.setPropertyInheritanceMethod, prop, old_inh))
                            graph.setPropertyInheritanceMethod(prop, inh_enum)
                        graph.setInputPropertyValueFromId(
                            pid, self.codec.json_to_sd_value(prop, list(log2_pair))
                        )
                    else:
                        graph.setInputPropertyValueFromId(pid, self.codec.json_to_sd_value(prop, raw_val))
                    updated_props[pid] = self.codec.sd_value_to_json(graph.getPropertyValue(prop))
                updated["properties"] = updated_props

            if metadata:
                updated_meta: dict[str, Any] = {}
                for mid, raw_val in metadata.items():
                    ann = graph.getPropertyFromId(mid, cat.Annotation)
                    if ann is None:
                        raise BridgeRPCError(
                            ErrorCode.PROPERTY_NOT_FOUND,
                            "PROPERTY_NOT_FOUND",
                            f"Graph annotation '{mid}' not found.",
                        )
                    old_ann = graph.getPropertyValue(ann)
                    if old_ann is not None:
                        inverse.append(partial(graph.setAnnotationPropertyValueFromId, mid, old_ann))
                    graph.setAnnotationPropertyValueFromId(mid, self.codec.json_to_sd_value(ann, raw_val))
                    updated_meta[mid] = self.codec.sd_value_to_json(graph.getPropertyValue(ann))
                updated["metadata"] = updated_meta

        return self.nodes._result(gid, graph, updated=updated)

    # ------------------------------------------------------------------
    # Node Detail, Delete, BBoxes, Layout, Annotations, PBR Outputs
    # ------------------------------------------------------------------
    def get_node_detail(self, params: dict[str, Any]) -> dict[str, Any]:
        node_ids = params.get("node_ids")
        graph_id = params.get("graph_id")
        only_non_default = bool(params.get("only_non_default", True))

        if not isinstance(node_ids, list) or not 1 <= len(node_ids) <= 64:
            raise _invalid("node_ids must contain 1 to 64 node IDs.")

        gid, graph = self.handles.resolve_graph(graph_id)
        rev = compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec)
        cat = self.env.get_property_category()

        details: list[dict[str, Any]] = []
        for raw_nid in node_ids:
            node = _get_node_or_error(graph, str(raw_nid))
            defn = node.getDefinition() if hasattr(node, "getDefinition") else None
            pos = node.getPosition() if hasattr(node, "getPosition") else None

            inputs_out: list[dict[str, Any]] = []
            for prop in sorted(list(node.getProperties(cat.Input) or []), key=lambda p: str(p.getId())):
                pid = str(prop.getId())
                connectable = bool(prop.isConnectable()) if hasattr(prop, "isConnectable") else False
                func_only = bool(prop.isFunctionOnly()) if hasattr(prop, "isFunctionOnly") else False
                has_fg = False
                if not connectable and hasattr(node, "getPropertyGraph"):
                    try:
                        has_fg = node.getPropertyGraph(prop) is not None
                    except SDK_ERRORS:
                        has_fg = False

                inh = None
                if hasattr(node, "getPropertyInheritanceMethod"):
                    try:
                        im = node.getPropertyInheritanceMethod(prop)
                        if im is not None:
                            inh = inheritance_to_name(im)
                    except SDK_ERRORS:
                        pass

                val_json = None
                def_json = None
                if not connectable and not func_only and not has_fg:
                    try:
                        val_json = self.codec.sd_value_to_json(node.getPropertyValue(prop))
                    except SDK_ERRORS:
                        val_json = "<unreadable>"
                    try:
                        if hasattr(prop, "getDefaultValue"):
                            def_json = self.codec.sd_value_to_json(prop.getDefaultValue())
                    except SDK_ERRORS:
                        def_json = None

                is_default = (val_json == def_json) and not has_fg and not connectable
                if only_non_default and is_default and not pid.startswith("$"):
                    continue

                entry: dict[str, Any] = {
                    "id": pid,
                    "label": prop.getLabel() if hasattr(prop, "getLabel") else pid,
                    "type": prop.getType().getId()
                    if (hasattr(prop, "getType") and prop.getType() is not None)
                    else "",
                    "connectable": connectable,
                    "function_only": func_only,
                    "has_function_graph": has_fg,
                }
                if inh is not None:
                    entry["inheritance"] = inh
                if not connectable and not func_only and not has_fg:
                    entry["value"] = val_json
                    entry["default"] = def_json
                inputs_out.append(entry)

            outputs_out = [
                {
                    "id": str(p.getId()),
                    "label": p.getLabel() if hasattr(p, "getLabel") else str(p.getId()),
                    "type": p.getType().getId()
                    if (hasattr(p, "getType") and p.getType() is not None)
                    else "",
                }
                for p in list(node.getProperties(cat.Output) or [])
            ]

            annotations_out: dict[str, Any] = {}
            for prop in list(node.getProperties(cat.Annotation) or []):
                pid = str(prop.getId())
                if hasattr(prop, "isFunctionOnly") and prop.isFunctionOnly():
                    continue
                try:
                    val = self.codec.sd_value_to_json(node.getPropertyValue(prop))
                    if val is not None and val != "" and val != []:
                        annotations_out[pid] = val
                except SDK_ERRORS:
                    pass

            details.append(
                {
                    "node_id": str(node.getIdentifier()),
                    "definition_id": str(defn.getId()) if defn is not None and hasattr(defn, "getId") else "",
                    "label": str(defn.getLabel()) if defn is not None and hasattr(defn, "getLabel") else "",
                    "position": [round(float(pos.x), 2), round(float(pos.y), 2)]
                    if pos is not None
                    else [0.0, 0.0],
                    "inputs": inputs_out,
                    "outputs": outputs_out,
                    "annotations": annotations_out,
                }
            )

        return {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "revision": rev,
            "nodes": details,
        }

    def delete_nodes(self, params: dict[str, Any]) -> dict[str, Any]:
        node_ids = params.get("node_ids")
        if not isinstance(node_ids, list) or not 1 <= len(node_ids) <= 256:
            raise _invalid("node_ids must contain 1 to 256 node IDs.")
        gid, graph, before = self.nodes._target(params)
        unique_ids = list(dict.fromkeys(str(n) for n in node_ids))
        targets = [_get_node_or_error(graph, nid) for nid in unique_ids]

        with self.nodes._edit("MCP: Delete Nodes", gid, graph, before):
            for node in targets:
                graph.deleteNode(node)

        return self.nodes._result(gid, graph, deleted_count=len(targets), deleted_node_ids=unique_ids)

    def get_node_bboxes(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        node_ids = params.get("node_ids")
        gid, graph = self.handles.resolve_graph(graph_id)

        app = self.env.get_app()
        raw_ui = app.getUIMgr() if hasattr(app, "getUIMgr") else self.env.get_ui_mgr()
        view_id: Optional[int] = None
        if (
            raw_ui is not None
            and hasattr(raw_ui, "getGraphViewIDCount")
            and hasattr(raw_ui, "getGraphViewIDAt")
        ):
            for idx in range(int(raw_ui.getGraphViewIDCount())):
                vid = int(raw_ui.getGraphViewIDAt(idx))
                if hasattr(raw_ui, "getGraphFromGraphViewID"):
                    vg = raw_ui.getGraphFromGraphViewID(vid)
                    if vg is not None and self.env.is_comp_graph(vg) and self.handles.get_graph_id(vg) == gid:
                        view_id = vid
                        break

        if view_id is None or raw_ui is None or not hasattr(raw_ui, "getGraphNodeBBox"):
            return {
                "instance_id": self.instance_id,
                "graph_id": gid,
                "measured": False,
                "bboxes": {},
            }

        nodes = (
            [_get_node_or_error(graph, str(nid)) for nid in node_ids]
            if node_ids
            else list(graph.getNodes() or [])
        )
        bboxes: dict[str, list[float]] = {}
        for node in nodes:
            try:
                bb = raw_ui.getGraphNodeBBox(view_id, node)
                if bb is not None:
                    bboxes[str(node.getIdentifier())] = [
                        float(bb.x),
                        float(bb.y),
                        float(bb.z),
                        float(bb.w),
                    ]
            except SDK_ERRORS:
                continue

        return {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "measured": bool(bboxes),
            "bboxes": bboxes,
        }

    def apply_layout(self, params: dict[str, Any]) -> dict[str, Any]:
        positions = params.get("positions") or {}
        frame_updates = params.get("frame_updates") or []
        if not isinstance(positions, dict):
            raise _invalid("positions must be an object mapping node_id -> [x, y].")
        if not isinstance(frame_updates, list):
            raise _invalid("frame_updates must be a list.")

        gid, graph, before = self.nodes._target(params)

        # Pre-validate node targets and finite coordinates.
        node_plan: list[tuple[Any, tuple[float, float]]] = []
        for nid, coords in positions.items():
            node = _get_node_or_error(graph, str(nid))
            if (
                not isinstance(coords, (list, tuple))
                or len(coords) != 2
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in coords)
            ):
                raise _invalid(f"Invalid coordinates for node '{nid}': {coords!r}")
            node_plan.append((node, (float(coords[0]), float(coords[1]))))

        # Pre-validate frame targets via session annotation_id.
        live_objs = {
            self.handles.get_annotation_id(gid, obj): obj for obj in list(graph.getGraphObjects() or [])
        }
        frame_plan: list[tuple[Any, tuple[float, float], tuple[float, float]]] = []
        for upd in frame_updates:
            if not isinstance(upd, dict) or upd.get("size") is None or upd.get("position") is None:
                raise _invalid("Frame updates require position and size.")
            _validate_geometry(upd)
            aid = str(upd.get("annotation_id") or "")
            obj = live_objs.get(aid)
            if obj is None or not hasattr(obj, "setSize"):
                raise BridgeRPCError(
                    ErrorCode.STALE_TARGET,
                    "STALE_TARGET",
                    f"Frame annotation '{aid}' is no longer present in graph '{gid}'.",
                )
            p = upd.get("position")
            s = upd.get("size")
            frame_plan.append((obj, (float(p[0]), float(p[1])), (float(s[0]), float(s[1]))))

        with self.nodes._edit("MCP: Auto-Layout Graph", gid, graph, before) as inverse:
            for node, (x, y) in node_plan:
                old_p = node.getPosition()
                inverse.append(partial(node.setPosition, self.env.make_float2(old_p.x, old_p.y)))
                node.setPosition(self.env.make_float2(x, y))
            for frame, (fx, fy), (fw, fh) in frame_plan:
                old_p = frame.getPosition()
                old_s = frame.getSize()
                inverse.append(partial(frame.setPosition, self.env.make_float2(old_p.x, old_p.y)))
                inverse.append(partial(frame.setSize, self.env.make_float2(old_s.x, old_s.y)))
                frame.setPosition(self.env.make_float2(fx, fy))
                frame.setSize(self.env.make_float2(fw, fh))

        return self.nodes._result(
            gid,
            graph,
            updated_nodes=len(node_plan),
            updated_frames=len(frame_plan),
        )

    def manage_annotations(self, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "").strip().lower()
        if action not in ("create_frame", "create_comment", "update", "delete"):
            raise _invalid("action must be create_frame, create_comment, update, or delete.")

        gid, graph, before = self.nodes._target(params)
        live_objs = {
            self.handles.get_annotation_id(gid, obj): obj for obj in list(graph.getGraphObjects() or [])
        }

        _validate_geometry(params)
        if action == "create_frame":
            title = str(params.get("title") or "Frame")
            desc = str(params.get("text") or params.get("description") or "")
            pos = params.get("position") or [0.0, 0.0]
            size = params.get("size") or [576.0, 384.0]
            color = params.get("color")

            with self.nodes._edit("MCP: Create Frame", gid, graph, before) as inverse:
                frame = _new_frame(self.env, graph)
                inverse.append(partial(graph.deleteGraphObject, frame))
                frame.setTitle(title)
                if desc:
                    frame.setDescription(desc)
                frame.setPosition(self.env.make_float2(float(pos[0]), float(pos[1])))
                frame.setSize(self.env.make_float2(float(size[0]), float(size[1])))
                if color is not None:
                    frame.setColor(_make_color_rgba(self.env, color))
                aid = self.handles.get_annotation_id(gid, frame)

            return self.nodes._result(gid, graph, action=action, annotation_id=aid)

        if action == "create_comment":
            text = str(params.get("text") or params.get("description") or "")
            parent_nid = params.get("parent_node_id")
            pos = params.get("position") or [0.0, 0.0]
            parent_node = _get_node_or_error(graph, str(parent_nid)) if parent_nid else None

            with self.nodes._edit("MCP: Create Comment", gid, graph, before) as inverse:
                comment = _new_comment(self.env, graph, parent_node)
                inverse.append(partial(graph.deleteGraphObject, comment))
                comment.setDescription(text)
                comment.setPosition(self.env.make_float2(float(pos[0]), float(pos[1])))
                aid = self.handles.get_annotation_id(gid, comment)

            return self.nodes._result(
                gid,
                graph,
                action=action,
                annotation_id=aid,
                parent_node_id=str(parent_nid) if parent_nid else None,
            )

        # update or delete require a live session annotation_id
        aid = str(params.get("annotation_id") or "")
        obj = live_objs.get(aid)
        if obj is None:
            raise BridgeRPCError(
                ErrorCode.STALE_TARGET,
                "STALE_TARGET",
                f"Annotation '{aid}' is not present in graph '{gid}' (handle may be stale after reopen/undo).",
                data={
                    "annotation_id": aid,
                    "suggestion": "Call sd_get_graph_summary to refresh annotation handles.",
                },
            )

        if action == "update":
            with self.nodes._edit("MCP: Update Annotation", gid, graph, before) as inverse:
                if "title" in params and params["title"] is not None:
                    if not hasattr(obj, "setTitle"):
                        raise _invalid("Target annotation does not support 'title'.")
                    old_t = obj.getTitle()
                    inverse.append(partial(obj.setTitle, old_t))
                    obj.setTitle(str(params["title"]))
                if "text" in params or "description" in params:
                    new_desc = str(params.get("text") if "text" in params else params.get("description"))
                    old_d = obj.getDescription()
                    inverse.append(partial(obj.setDescription, old_d))
                    obj.setDescription(new_desc)
                if "position" in params and params["position"] is not None:
                    p = params["position"]
                    old_p = obj.getPosition()
                    inverse.append(partial(obj.setPosition, self.env.make_float2(old_p.x, old_p.y)))
                    obj.setPosition(self.env.make_float2(float(p[0]), float(p[1])))
                if "size" in params and params["size"] is not None:
                    if not hasattr(obj, "setSize"):
                        raise _invalid("Target annotation does not support 'size'.")
                    s = params["size"]
                    old_s = obj.getSize()
                    inverse.append(partial(obj.setSize, self.env.make_float2(old_s.x, old_s.y)))
                    obj.setSize(self.env.make_float2(float(s[0]), float(s[1])))
                if "color" in params and params["color"] is not None:
                    if not hasattr(obj, "setColor"):
                        raise _invalid("Target annotation does not support 'color'.")
                    old_c = obj.getColor()
                    inverse.append(partial(obj.setColor, old_c))
                    obj.setColor(_make_color_rgba(self.env, params["color"]))
            return self.nodes._result(gid, graph, action=action, annotation_id=aid)

        # delete
        with self.nodes._edit("MCP: Delete Annotation", gid, graph, before):
            graph.deleteGraphObject(obj)
        return self.nodes._result(gid, graph, action=action, deleted_annotation_id=aid)

    def setup_pbr_outputs(self, params: dict[str, Any]) -> dict[str, Any]:
        workflow = str(params.get("workflow") or "metallic_roughness").strip().lower()
        channels = params.get("channels")
        normal_format = str(params.get("normal_format") or "directx").strip().lower()

        if workflow not in ("metallic_roughness", "specular_glossiness"):
            raise _invalid("workflow must be 'metallic_roughness' or 'specular_glossiness'.")
        if normal_format not in ("opengl", "directx"):
            raise _invalid("normal_format must be 'opengl' or 'directx'.")

        presets = (
            PBR_METALLIC_ROUGHNESS_OUTPUTS
            if workflow == "metallic_roughness"
            else PBR_SPECULAR_GLOSSINESS_OUTPUTS
        )
        preset_map = {u: (u, lbl, cs) for u, lbl, cs in presets}
        if channels is not None:
            if not isinstance(channels, list) or not channels:
                raise _invalid("channels must be a non-empty list of PBR channel names.")
            desired = []
            if (
                len(channels) > 256
                or any(not isinstance(ch, str) for ch in channels)
                or len(set(channels)) != len(channels)
            ):
                raise _invalid("Expected up to 256 distinct channel names.")
            for ch in channels:
                if not ch.strip() or ch != ch.strip():
                    raise _invalid("PBR channels must be distinct, non-empty identifiers.")
                key = ch
                if key in preset_map:
                    desired.append(preset_map[key])
                else:
                    cs = "sRGB" if key.lower() in ("basecolor", "diffuse", "emissive") else ""
                    desired.append((key, key, cs))
        else:
            desired = list(presets)

        gid, graph, before = self.nodes._target(params)
        cat = self.env.get_property_category()

        # Prefer the declared usage. Never erase packed maps or silently choose
        # between two nodes claiming the same channel.
        wanted = {entry[0] for entry in desired}
        existing_by_usage: dict[str, Any] = {}
        for node in graph.getNodes() or []:
            defn = node.getDefinition()
            if defn is None or str(defn.getId()) != "sbs::compositing::output":
                continue
            id_prop = node.getPropertyFromId("identifier", cat.Annotation)
            usage_prop = node.getPropertyFromId("usages", cat.Annotation)
            ident = self.codec.sd_value_to_json(node.getPropertyValue(id_prop)) if id_prop else None
            usages = self.codec.sd_value_to_json(node.getPropertyValue(usage_prop)) if usage_prop else []
            keys = {u.get("name") if isinstance(u, dict) else u for u in usages or []}
            matches = wanted.intersection(keys | {ident})
            if not matches:
                continue
            if len(matches) != 1 or len(usages or []) > 1 or (keys and keys != matches):
                raise _invalid(f"Ambiguous or packed PBR output {ident!r}.")
            key = matches.pop()
            if key in existing_by_usage:
                raise _invalid(f"Multiple outputs match {key!r}.")
            existing_by_usage[key] = node

        outputs_map: dict[str, str] = {}
        created_count = 0
        normalized_count = 0

        with self.nodes._edit(f"MCP: Setup PBR Outputs ({workflow})", gid, graph, before) as inverse:
            for idx, (usage_name, label, color_space) in enumerate(desired):
                node = existing_by_usage.get(usage_name)
                creating = node is None
                if node is None:
                    node = graph.newNode("sbs::compositing::output")
                    inverse.append(partial(graph.deleteNode, node))
                    node.setPosition(self.env.make_float2(576.0, idx * 192.0))
                    created_count += 1
                else:
                    normalized_count += 1

                for ann_id, val in (
                    ("identifier", usage_name),
                    ("label", label),
                    ("usages", [{"name": usage_name, "components": "RGBA", "color_space": color_space}]),
                ):
                    prop = node.getPropertyFromId(ann_id, cat.Annotation)
                    if prop is not None:
                        old_v = node.getPropertyValue(prop)
                        if not creating and ann_id == "identifier" and self.codec.sd_value_to_json(old_v):
                            continue
                        if not creating and old_v is not None:
                            inverse.append(partial(node.setAnnotationPropertyValueFromId, ann_id, old_v))
                        node.setAnnotationPropertyValueFromId(ann_id, self.codec.json_to_sd_value(prop, val))

                outputs_map[usage_name] = str(node.getIdentifier())

        return self.nodes._result(
            gid,
            graph,
            workflow=workflow,
            normal_format=normal_format,
            normal_format_applied=False,
            warnings=["Output annotations do not change the upstream normal Y convention."]
            if "normal" in outputs_map
            else [],
            created_count=created_count,
            normalized_count=normalized_count,
            outputs=outputs_map,
        )

    # ------------------------------------------------------------------
    # Declarative Batch Commit (graph.build_batch)
    # ------------------------------------------------------------------
    def build_batch(self, params: dict[str, Any]) -> dict[str, Any]:
        node_specs = params.get("nodes") or []
        conn_specs = params.get("connections") or []
        frame_spec = params.get("frame")
        comment_specs = params.get("comments") or []
        undo_label = str(params.get("undo_label") or "MCP: Build Graph Batch")

        if not isinstance(node_specs, list) or not 1 <= len(node_specs) <= 256:
            raise _invalid("nodes must contain 1 to 256 node specs.")
        if not isinstance(conn_specs, list) or len(conn_specs) > 512:
            raise _invalid("connections must be a list of at most 512 edges.")

        if not isinstance(comment_specs, list) or len(comment_specs) > 256:
            raise _invalid("comments must be a list of at most 256 items.")
        for item in [*node_specs, *comment_specs, *([frame_spec] if frame_spec is not None else [])]:
            if not isinstance(item, dict):
                raise _invalid("Expected object for each node, frame and comment.")
            _validate_geometry(item)

        edges: list[tuple[str, str, str, str]] = []
        gid, graph, before = self.nodes._target(params, edges=edges)

        # Pre-validate refs and pre-resolve any library resources BEFORE UndoGroup.
        seen_refs: set[str] = set()
        resolved_resources: dict[str, Any] = {}
        for spec in node_specs:
            if not isinstance(spec, dict):
                raise _invalid("Each node spec must be an object.")
            ref = spec.get("ref")
            uri = spec.get("type")
            if not isinstance(ref, str) or not ref.strip() or ref.startswith("existing:") or ref in seen_refs:
                raise _invalid(f"Duplicate or invalid node ref: {ref!r}")
            if not isinstance(uri, str) or not uri.startswith(("sbs::compositing::", "library://builtin/")):
                raise _invalid(f"Unsupported node type URI for '{ref}': {uri!r}")
            seen_refs.add(ref)
            if uri.startswith("library://"):
                resolved_resources[ref] = _resolve_library_resource(self.env, uri)

        if resolved_resources:
            # Re-verify revision after package loading in case nested event loop ran.
            edges = []
            gid, graph, before = self.nodes._target(params, edges=edges)

        # Validate connections referencing existing nodes don't overwrite occupied inputs.
        cat = self.env.get_property_category()
        targets: set[tuple[str, str]] = set()
        for c in conn_specs:
            if not isinstance(c, dict) or any(
                not isinstance(c.get(k), str) or not c[k] for k in ("from_ref", "to_ref", "to_pin")
            ):
                raise _invalid("Invalid batch edge.")
            to_ref, to_pin = c["to_ref"], c["to_pin"]
            for ref in (c["from_ref"], to_ref):
                if ref.startswith("existing:"):
                    _get_node_or_error(graph, ref[9:])
                elif ref not in seen_refs:
                    raise _invalid(f"Unknown connection ref: {ref!r}")
            if (to_ref, to_pin) in targets:
                raise _invalid(f"Duplicate batch connection targeting '{to_ref}.{to_pin}'.")
            targets.add((to_ref, to_pin))
            if to_ref.startswith("existing:"):
                ex_node = _get_node_or_error(graph, to_ref[len("existing:") :])
                prop = _find_connectable_input_prop(ex_node, to_pin, cat)
                if list(ex_node.getPropertyConnections(prop) or []):
                    raise BridgeRPCError(
                        ErrorCode.PIN_TYPE_MISMATCH,
                        "PIN_TYPE_MISMATCH",
                        f"Existing input '{ex_node.getIdentifier()}.{to_pin}' is already occupied; batch build refuses overwriting existing connections.",
                    )

        # Cycle detection across existing + batch edges.
        deps: dict[str, set[str]] = {}
        for src, _, dst, _ in edges:
            deps.setdefault(f"existing:{dst}", set()).add(f"existing:{src}")
        for c in conn_specs:
            deps.setdefault(str(c["to_ref"]), set()).add(str(c["from_ref"]))
        try:
            TopologicalSorter(deps).prepare()
        except CycleError as exc:
            raise _invalid("Batch connections would introduce a cycle.") from exc

        ref_to_node: dict[str, Any] = {}
        created_map: dict[str, str] = {}
        connected_summary: list[dict[str, str]] = []
        created_frame_id: Optional[str] = None
        created_comment_ids: list[str] = []

        with self.nodes._edit(undo_label, gid, graph, before) as inverse:
            for spec in node_specs:
                ref = spec["ref"]
                uri = spec["type"]
                res = resolved_resources.get(ref)
                node = graph.newInstanceNode(res) if res is not None else graph.newNode(uri)
                if node is None:
                    raise BridgeRPCError(
                        ErrorCode.NODE_DEFINITION_NOT_FOUND,
                        "NODE_DEFINITION_NOT_FOUND",
                        f"Designer failed to instantiate '{uri}' for ref '{ref}'.",
                    )
                inverse.append(partial(graph.deleteNode, node))
                pos = spec.get("position")
                if pos is not None:
                    node.setPosition(self.env.make_float2(float(pos[0]), float(pos[1])))
                if spec.get("params") or spec.get("inheritance") or spec.get("annotations"):
                    self.nodes._apply_updates(node, spec, graph, None)
                ref_to_node[ref] = node
                created_map[ref] = str(node.getIdentifier())

            def _resolve_ref_node(r: str) -> Any:
                if r.startswith("existing:"):
                    return _get_node_or_error(graph, r[len("existing:") :])
                if r in ref_to_node:
                    return ref_to_node[r]
                raise _invalid(f"Unknown connection ref: {r!r}")

            for c in conn_specs:
                src_node = _resolve_ref_node(str(c["from_ref"]))
                dst_node = _resolve_ref_node(str(c["to_ref"]))
                from_pin = _find_output_pin_id(src_node, c.get("from_pin"), cat)
                to_pin = str(c["to_pin"])
                _find_connectable_input_prop(dst_node, to_pin, cat)
                conn = _connect(src_node, from_pin, dst_node, to_pin)
                inverse.append(conn.disconnect)
                connected_summary.append(
                    {
                        "from_node": str(src_node.getIdentifier()),
                        "from_pin": from_pin,
                        "to_node": str(dst_node.getIdentifier()),
                        "to_pin": to_pin,
                    }
                )

            if isinstance(frame_spec, dict):
                frame = _new_frame(self.env, graph)
                inverse.append(partial(graph.deleteGraphObject, frame))
                frame.setTitle(str(frame_spec.get("title") or "Batch"))
                if frame_spec.get("description"):
                    frame.setDescription(str(frame_spec["description"]))
                fpos = frame_spec.get("position") or [-96.0, -96.0]
                fsize = frame_spec.get("size") or [576.0, 384.0]
                frame.setPosition(self.env.make_float2(float(fpos[0]), float(fpos[1])))
                frame.setSize(self.env.make_float2(float(fsize[0]), float(fsize[1])))
                if frame_spec.get("color") is not None:
                    frame.setColor(_make_color_rgba(self.env, frame_spec["color"]))
                created_frame_id = self.handles.get_annotation_id(gid, frame)

            for cspec in comment_specs:
                parent_ref = cspec.get("parent_ref")
                pnode = _resolve_ref_node(str(parent_ref)) if parent_ref else None
                comment = _new_comment(self.env, graph, pnode)
                inverse.append(partial(graph.deleteGraphObject, comment))
                comment.setDescription(str(cspec.get("text") or ""))
                cpos = cspec.get("position") or [0.0, 0.0]
                comment.setPosition(self.env.make_float2(float(cpos[0]), float(cpos[1])))
                created_comment_ids.append(self.handles.get_annotation_id(gid, comment))

        return self.nodes._result(
            gid,
            graph,
            created_nodes=created_map,
            connections=connected_summary,
            frame_id=created_frame_id,
            comment_ids=created_comment_ids,
            warnings=[],
        )

    # ------------------------------------------------------------------
    # Catalog Helpers (Roots & Live Fallback Schema Introspection)
    # ------------------------------------------------------------------
    def catalog_get_roots(self, params: dict[str, Any]) -> dict[str, Any]:
        res_dir = self.env.get_default_resources_dir()
        roots: dict[str, str] = {}
        if res_dir is not None:
            pkg_dir = (res_dir / "packages").resolve()
            if pkg_dir.is_dir():
                roots["builtin"] = str(pkg_dir)
        return {
            "instance_id": self.instance_id,
            "designer_version": self.env.get_designer_version(),
            "roots": roots,
        }

    def catalog_inspect_node_schema(self, params: dict[str, Any]) -> dict[str, Any]:
        """Inspect a node definition's live schema by probing a temporary node inside an isolated package."""
        type_uri = str(params.get("type_uri") or "")
        if not type_uri.startswith(("sbs::compositing::", "library://builtin/")):
            raise _invalid("type_uri must start with 'sbs::compositing::' or 'library://builtin/'.")

        pkg_mgr = self.env.get_package_mgr()
        tmp_pkg = pkg_mgr.newUserPackage()
        try:
            g = self.env.new_comp_graph(tmp_pkg)
            if type_uri.startswith("library://"):
                res = _resolve_library_resource(self.env, type_uri)
                node = g.newInstanceNode(res)
            else:
                node = g.newNode(type_uri)
            if node is None:
                raise BridgeRPCError(
                    ErrorCode.NODE_DEFINITION_NOT_FOUND,
                    "NODE_DEFINITION_NOT_FOUND",
                    f"Node '{type_uri}' could not be instantiated for schema introspection.",
                )
            cat = self.env.get_property_category()
            defn = node.getDefinition()
            inputs = []
            for p in list(node.getProperties(cat.Input) or []):
                connectable = bool(p.isConnectable()) if hasattr(p, "isConnectable") else False
                func_only = bool(p.isFunctionOnly()) if hasattr(p, "isFunctionOnly") else False
                default_val = None
                if not connectable and not func_only and hasattr(p, "getDefaultValue"):
                    try:
                        default_val = self.codec.sd_value_to_json(p.getDefaultValue())
                    except SDK_ERRORS:
                        default_val = None
                inputs.append(
                    {
                        "id": str(p.getId()),
                        "label": p.getLabel() if hasattr(p, "getLabel") else str(p.getId()),
                        "type": p.getType().getId()
                        if (hasattr(p, "getType") and p.getType() is not None)
                        else "",
                        "connectable": connectable,
                        "function_only": func_only,
                        "default": default_val,
                    }
                )
            outputs = [
                {
                    "id": str(p.getId()),
                    "label": p.getLabel() if hasattr(p, "getLabel") else str(p.getId()),
                    "type": p.getType().getId()
                    if (hasattr(p, "getType") and p.getType() is not None)
                    else "",
                }
                for p in list(node.getProperties(cat.Output) or [])
            ]
            return {
                "type_uri": type_uri,
                "kind": "library" if type_uri.startswith("library://") else "atomic",
                "label": defn.getLabel() if (defn is not None and hasattr(defn, "getLabel")) else type_uri,
                "source": "live_plugin_introspection",
                "inputs": inputs,
                "outputs": outputs,
            }
        finally:
            try:
                pkg_mgr.unloadUserPackage(tmp_pkg)
            except SDK_ERRORS:
                pass
