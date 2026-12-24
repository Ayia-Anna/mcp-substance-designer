from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any, Optional

from .protocol import BridgeRPCError, ErrorCode
from .sd_env import SDEnv, connection_endpoints
from .sd_value_codec import SDValueCodec, inheritance_to_name
from .sdk_errors import SDK_ERRORS


class HandleRegistry:
    """Issues session-scoped package_id, graph_id, and annotation_id handles.

    Validates live object membership against the current Designer workspace on
    every resolution so closed, reopened, or invalidated objects fail with STALE_TARGET.
    """

    def __init__(self, env: SDEnv) -> None:
        self.env = env
        self._pkg_ids: dict[str, str] = {}
        self._graph_ids: dict[tuple[str, str], str] = {}
        self._ann_ids: dict[tuple[str, int], str] = {}
        self._session = secrets.token_hex(6)
        self._seq = 0
        self.needs_review: set[str] = set()

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._session}_{self._seq}"

    @staticmethod
    def _obj_key(obj: Any) -> int:
        handle = getattr(obj, "mHandle", None)
        handle = getattr(handle, "value", handle)
        if isinstance(handle, int) and handle != 0:
            return handle
        return id(obj)

    @staticmethod
    def _uid(obj):
        # Designer may return fresh wrappers for the same native resource.
        uid = obj.getUID()
        if not uid:
            raise BridgeRPCError(ErrorCode.STALE_TARGET, "STALE_TARGET", "Missing Designer resource UID")
        return str(uid)

    def get_package_id(self, package: Any) -> str:
        key = self._uid(package)
        if key not in self._pkg_ids:
            self._pkg_ids[key] = self._next_id("pkg")
        return self._pkg_ids[key]

    def get_graph_id(self, graph: Any) -> str:
        key = (self.get_package_id(graph.getPackage()), self._uid(graph))
        if key not in self._graph_ids:
            self._graph_ids[key] = self._next_id("grp")
        return self._graph_ids[key]

    def invalidate_closed(self, *args):
        live = {self._uid(pkg) for pkg in self.iter_packages(include_system=True)}
        for uid in self._pkg_ids.keys() - live:
            pid = self._pkg_ids.pop(uid)
            self._graph_ids = {k: v for k, v in self._graph_ids.items() if k[0] != pid}
        self._ann_ids.clear()
        self.needs_review.intersection_update(self._graph_ids.values())

    def get_annotation_id(self, graph_id: str, obj: Any) -> str:
        key = (graph_id, self._obj_key(obj))
        if key not in self._ann_ids:
            self._ann_ids[key] = self._next_id("ann")
        return self._ann_ids[key]

    def iter_packages(self, include_system: bool = False) -> list[Any]:
        pkg_mgr = self.env.get_package_mgr()
        pkgs = pkg_mgr.getPackages() if include_system else pkg_mgr.getUserPackages()
        return list(pkgs) if pkgs is not None else []

    def iter_package_graphs(self, package: Any) -> list[Any]:
        resources = package.getChildrenResources(True)
        if resources is None:
            return []
        return [res for res in resources if self.env.is_comp_graph(res)]

    def resolve_package(self, package_id: Optional[str]) -> tuple[str, Any]:
        pkgs = self.iter_packages(include_system=False)
        matches = [pkg for pkg in pkgs if self.get_package_id(pkg) == package_id]
        if len(matches) == 1:
            return package_id, matches[0]

        raise BridgeRPCError(
            ErrorCode.STALE_TARGET,
            "STALE_TARGET",
            f"Package '{package_id}' was not found among currently open user packages.",
            data={
                "package_id": package_id,
                "suggestion": "Call sd_list_packages to refresh package handles.",
            },
        )

    def resolve_graph(self, graph_id: Optional[str], *, user_only: bool = False) -> tuple[str, Any]:
        if graph_id is None:
            ui_mgr = self.env.get_ui_mgr()
            curr = (
                ui_mgr.getCurrentGraph()
                if (ui_mgr is not None and hasattr(ui_mgr, "getCurrentGraph"))
                else None
            )
            if curr is not None and self.env.is_comp_graph(curr):
                return self.get_graph_id(curr), curr
            raise BridgeRPCError(
                ErrorCode.NO_ACTIVE_GRAPH,
                "NO_ACTIVE_GRAPH",
                "No active compositing graph in Substance Designer; pass an explicit graph_id or create one.",
            )

        owners = {pid for (pid, _), gid in self._graph_ids.items() if gid == graph_id}
        matches = []
        for pkg in self.iter_packages(include_system=not user_only):
            pid = self.get_package_id(pkg)
            if pid not in owners:
                continue
            matches.extend(g for g in self.iter_package_graphs(pkg) if self.get_graph_id(g) == graph_id)
        if len(matches) == 1:
            return graph_id, matches[0]

        raise BridgeRPCError(
            ErrorCode.STALE_TARGET,
            "STALE_TARGET",
            f"Graph '{graph_id}' was not found in open packages (it may have been closed or reopened).",
            data={"graph_id": graph_id, "suggestion": "Call sd_list_packages to refresh graph handles."},
        )


def _node_ref_url(node: Any) -> Optional[str]:
    if hasattr(node, "getReferencedResource"):
        try:
            res = node.getReferencedResource()
            if res is not None and hasattr(res, "getUrl"):
                return str(res.getUrl())
        except SDK_ERRORS:
            pass
    return None


def _function_snapshot(graph, cat, codec):
    records = {}
    for node in graph.getNodes() or []:
        values = {}
        edges = []
        for prop in node.getProperties(cat.Input) or []:
            key = str(prop.getId())
            if prop.isConnectable():
                for conn in node.getPropertyConnections(prop) or []:
                    source, output, _, _ = connection_endpoints(conn)
                    edges.append((str(source.getIdentifier()), output, key))
            elif not prop.isFunctionOnly():
                values[key] = codec.sd_value_to_json(node.getPropertyValue(prop))
        records[str(node.getIdentifier())] = {
            "definition": str(node.getDefinition().getId()),
            "values": values,
            "edges": sorted(edges),
        }
    return {"nodes": records, "outputs": sorted(str(n.getIdentifier()) for n in graph.getOutputNodes() or [])}


def graph_presets(graph, codec):
    return [
        {
            "label": str(preset.getLabel()),
            "inputs": {
                str(pin.getIdentifier()): codec.sd_value_to_json(pin.getValue())
                for pin in preset.getInputs() or []
            },
        }
        for preset in graph.getPresets() or []
    ]


def compute_graph_revision(
    instance_id: str,
    graph_id: str,
    graph: Any,
    env: SDEnv,
    codec: SDValueCodec,
    *,
    edges_out: Optional[list] = None,
    summary_nodes: Optional[list] = None,
    presets_out: Optional[list] = None,
) -> str:
    """Compute a deterministic strict structural digest on the main thread.

    Captures node IDs, definitions/resources, full connection endpoints, positions,
    input values, inheritance methods, function graphs, presets,
    output annotations, and graph objects. Never calls getPropertyValue() on
    function-only properties.
    """
    prop_cat = env.get_property_category()
    nodes = list(graph.getNodes() or [])
    nodes_sorted = sorted(nodes, key=lambda n: str(n.getIdentifier()))

    node_records: list[dict[str, Any]] = []
    edge_records: list[tuple[str, str, str, str]] = []

    for node in nodes_sorted:
        nid = str(node.getIdentifier())
        defn = node.getDefinition() if hasattr(node, "getDefinition") else None
        def_id = str(defn.getId()) if defn is not None and hasattr(defn, "getId") else ""
        pos = node.getPosition() if hasattr(node, "getPosition") else None
        pos_list = [float(pos.x), float(pos.y)] if pos is not None else [0.0, 0.0]

        inputs_snapshot: list[dict[str, Any]] = []
        in_props = sorted(
            list(node.getProperties(prop_cat.Input) or []),
            key=lambda p: str(p.getId()),
        )
        for prop in in_props:
            pid = str(prop.getId())
            func_only = bool(prop.isFunctionOnly()) if hasattr(prop, "isFunctionOnly") else False
            connectable = prop.isConnectable()
            has_func_graph = False
            if not connectable and hasattr(node, "getPropertyGraph"):
                try:
                    function = node.getPropertyGraph(prop)
                    has_func_graph = function is not None
                except SDK_ERRORS:
                    has_func_graph = False

            entry: dict[str, Any] = {"id": pid}
            if has_func_graph:
                entry["function"] = _function_snapshot(function, prop_cat, codec)

            if hasattr(node, "getPropertyInheritanceMethod"):
                try:
                    inh = node.getPropertyInheritanceMethod(prop)
                    if inh is not None:
                        entry["inheritance"] = inheritance_to_name(inh)
                except SDK_ERRORS:
                    pass

            if not func_only and not connectable and not has_func_graph:
                try:
                    # The digest is private: hashing actual values avoids a second native
                    # lookup for every default, including defaults changed by a dependency.
                    entry["value"] = codec.sd_value_to_json(node.getPropertyValue(prop))
                except SDK_ERRORS:
                    entry["unreadable"] = True

            if len(entry) > 1:
                inputs_snapshot.append(entry)

            # Collect incoming connections
            if connectable:
                conns = list(node.getPropertyConnections(prop) or [])
                for conn in conns:
                    source, output, _, _ = connection_endpoints(conn)
                    edge_records.append((str(source.getIdentifier()), output, nid, pid))

        ann_snapshot: list[dict[str, Any]] = []
        ann_props = sorted(
            list(node.getProperties(prop_cat.Annotation) or []),
            key=lambda p: str(p.getId()),
        )
        for prop in ann_props:
            pid = str(prop.getId())
            if not prop.isFunctionOnly():
                try:
                    val = codec.sd_value_to_json(node.getPropertyValue(prop))
                    if val is not None and val != "" and val != []:
                        ann_snapshot.append({"id": pid, "value": val})
                except SDK_ERRORS:
                    pass

        ref_url = _node_ref_url(node)
        if summary_nodes is not None:
            # Reuse this scan, without putting localized labels into the digest.
            summary_nodes.append(
                (
                    nid,
                    def_id,
                    defn.getLabel() if hasattr(defn, "getLabel") else "",
                    pos_list,
                    ref_url,
                    {a["id"]: a["value"] for a in ann_snapshot},
                )
            )
        node_records.append(
            {
                "id": nid,
                "def": def_id,
                "ref": ref_url,
                "pos": pos_list,
                "inputs": inputs_snapshot,
                "annotations": ann_snapshot,
            }
        )

    edge_records.sort()
    if edges_out is not None:
        edges_out.extend(edge_records)

    graph_objs = list(graph.getGraphObjects() or []) if hasattr(graph, "getGraphObjects") else []
    obj_records = []
    for obj in graph_objs:
        pos = obj.getPosition() if hasattr(obj, "getPosition") else None
        rec = {
            "cls": type(obj).__name__,
            "pos": [float(pos.x), float(pos.y)] if pos is not None else [0.0, 0.0],
            "desc": obj.getDescription() if hasattr(obj, "getDescription") else "",
        }
        if hasattr(obj, "getTitle"):
            rec["title"] = obj.getTitle()
        if hasattr(obj, "getSize"):
            sz = obj.getSize()
            rec["size"] = [round(float(sz.x), 3), round(float(sz.y), 3)]
        if hasattr(obj, "getColor"):
            rec["color"] = codec.sd_value_to_json(obj.getColor())
        if hasattr(obj, "getParent"):
            owner = obj.getParent()
            rec["parent"] = str(owner.getIdentifier()) if owner is not None else None
        obj_records.append(rec)
    obj_records.sort(key=lambda r: json.dumps(r, sort_keys=True))

    graph_values = {}
    for category in (prop_cat.Input, prop_cat.Annotation):
        values = {}
        for prop in graph.getProperties(category) or []:
            if prop.isFunctionOnly():
                continue
            try:
                value = codec.sd_value_to_json(graph.getPropertyValue(prop))
            except SDK_ERRORS:
                value = {"unreadable": True}
            item = {"value": value}
            if (category == prop_cat.Input and not str(prop.getId()).startswith("$")
                    and hasattr(graph, "getPropertyAnnotationValueFromId")):
                item["annotations"] = {
                    str(ann.getId()): codec.sd_value_to_json(
                        graph.getPropertyAnnotationValueFromId(prop, ann.getId())
                    )
                    for ann in graph.getPropertyAnnotations(prop) or []
                }
            if category == prop_cat.Input and hasattr(graph, "getPropertyInheritanceMethod"):
                try:
                    item["inheritance"] = inheritance_to_name(graph.getPropertyInheritanceMethod(prop))
                except SDK_ERRORS:
                    pass
            values[str(prop.getId())] = item
        graph_values[category.name] = values

    presets = graph_presets(graph, codec) if hasattr(graph, "getPresets") else []
    if presets_out is not None:
        presets_out.extend(presets)
    parent = graph.getDefaultParentSize() if hasattr(graph, "getDefaultParentSize") else None
    payload = {
        "instance_id": instance_id,
        "graph_type": graph.getGraphType() if hasattr(graph, "getGraphType") else None,
        "graph_properties": graph_values,
        "presets": presets,
        "parent_size": [int(parent.x), int(parent.y)] if parent is not None else None,
        "graph_id": graph_id,
        "graph_identifier": str(graph.getIdentifier()) if hasattr(graph, "getIdentifier") else "",
        "nodes": node_records,
        "edges": edge_records,
        "objects": obj_records,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"rev_{digest[:16]}"


def compute_package_revision(
    instance_id: str,
    package_id: str,
    package: Any,
    handles: HandleRegistry,
    env: SDEnv,
    codec: SDValueCodec,
) -> str:
    resources = list(package.getChildrenResources(True) or [])
    res_entries = []
    for res in resources:
        entry: dict[str, Any] = {
            "id": str(res.getIdentifier()) if hasattr(res, "getIdentifier") else "",
            "url": str(res.getUrl()) if hasattr(res, "getUrl") else "",
            "cls": type(res).__name__,
        }
        if env.is_comp_graph(res):
            gid = handles.get_graph_id(res)
            entry["graph_rev"] = compute_graph_revision(instance_id, gid, res, env, codec)
        res_entries.append(entry)
    res_entries.sort(key=lambda r: (r["url"], r["id"], r["cls"]))
    payload = {
        "instance_id": instance_id,
        "package_id": package_id,
        "file_path": str(package.getFilePath()) if hasattr(package, "getFilePath") else "",
        "resources": res_entries,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"pkgrev_{digest[:16]}"


def verify_expected_revision(
    actual_revision: str,
    expected_revision: Optional[str],
    *,
    conflict_policy: str = "strict",
    target_label: str = "graph",
) -> None:
    if conflict_policy != "strict":
        raise BridgeRPCError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            "UNSUPPORTED_CAPABILITY",
            f"conflict_policy={conflict_policy!r} is not enabled in Phase 1; use 'strict'.",
            data={"supported_policies": ["strict"]},
        )
    if not expected_revision or not isinstance(expected_revision, str):
        raise BridgeRPCError(
            ErrorCode.STALE_TARGET,
            "STALE_TARGET",
            f"expected_revision is required before modifying an existing {target_label}.",
            data={
                "current_revision": actual_revision,
                "suggestion": "Read the latest summary first and pass its revision as expected_revision.",
            },
        )
    if actual_revision != expected_revision:
        raise BridgeRPCError(
            ErrorCode.STALE_TARGET,
            "STALE_TARGET",
            f"Revision mismatch on {target_label}: expected '{expected_revision}', actual '{actual_revision}'.",
            data={
                "expected_revision": expected_revision,
                "current_revision": actual_revision,
                "recovery": "not_started",
                "suggestion": "Refresh summary/packages to incorporate manual or concurrent edits before retrying.",
            },
        )
