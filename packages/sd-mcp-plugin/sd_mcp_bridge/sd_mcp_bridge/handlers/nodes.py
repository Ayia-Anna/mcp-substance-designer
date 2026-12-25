from __future__ import annotations

import math
import time
from contextlib import contextmanager
from functools import partial
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

from ..protocol import BridgeRPCError, ErrorCode
from ..revisions import HandleRegistry, compute_graph_revision, verify_expected_revision
from ..sd_env import SDEnv, check_compute_budget, connection_endpoints, parent_size
from ..sd_value_codec import (
    SDValueCodec,
    inheritance_to_name,
    normalize_inheritance_mode,
    parse_outputsize_spec,
)
from ..sdk_errors import SDK_ERRORS


def _get_node_or_error(graph: Any, node_id: str) -> Any:
    node = graph.getNodeFromId(str(node_id))
    if node is None:
        raise BridgeRPCError(
            ErrorCode.STALE_TARGET,
            "STALE_TARGET",
            f"Node '{node_id}' does not exist in graph '{graph.getIdentifier()}'.",
            data={"node_id": node_id, "recovery": "not_started"},
        )
    return node


def _resolve_library_resource(env: SDEnv, type_uri: str, *, cleanup=None) -> Any:
    """Resolve `library://builtin/<rel_sbs>#<graph_id>` within DefaultResourcesDir/packages."""
    prefix = "library://builtin/"
    if not type_uri.startswith(prefix) or "#" not in type_uri:
        raise BridgeRPCError(
            ErrorCode.NODE_DEFINITION_NOT_FOUND,
            "NODE_DEFINITION_NOT_FOUND",
            f"Unsupported node type URI '{type_uri}'. Expected 'sbs::compositing::*' or 'library://builtin/<pkg.sbs>#<graph_id>'.",
        )
    rest = type_uri[len(prefix) :]
    rel_pkg, graph_url = rest.split("#", 1)
    rel_pkg = unquote(rel_pkg)
    graph_url = unquote(graph_url)
    if (
        not graph_url
        or any(ch in graph_url for ch in ("?", "#", ":", "\\", "\x00"))
        or any(part in ("", ".", "..") for part in graph_url.split("/"))
    ):
        raise _invalid("Expected a package-local graph identifier without a dependency or URL scheme.")

    res_dir = env.get_default_resources_dir()
    if res_dir is None:
        raise BridgeRPCError(
            ErrorCode.NODE_DEFINITION_NOT_FOUND,
            "NODE_DEFINITION_NOT_FOUND",
            "Could not locate Substance Designer DefaultResourcesDir.",
        )
    packages_root = (res_dir / "packages").resolve()
    target_path = (packages_root / rel_pkg).resolve()
    try:
        target_path.relative_to(packages_root)
    except ValueError:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Library resource path '{rel_pkg}' escapes Designer builtin packages directory.",
        ) from None

    if target_path.suffix.lower() != ".sbs" or not target_path.is_file():
        raise BridgeRPCError(
            ErrorCode.NODE_DEFINITION_NOT_FOUND,
            "NODE_DEFINITION_NOT_FOUND",
            f"Builtin package not found: '{rel_pkg}'.",
        )

    pkg_mgr = env.get_package_mgr()
    pkg = None
    if hasattr(pkg_mgr, "getUserPackageFromFilePath"):
        pkg = pkg_mgr.getUserPackageFromFilePath(str(target_path))
    if pkg is None:
        for existing in list(pkg_mgr.getPackages() or []):
            fp = existing.getFilePath() if hasattr(existing, "getFilePath") else ""
            if fp and Path(fp).resolve() == target_path:
                pkg = existing
                break
    if pkg is None:
        pkg = pkg_mgr.loadUserPackage(str(target_path), False, False)
        if pkg is not None and cleanup is not None:
            cleanup.callback(pkg_mgr.unloadUserPackage, pkg)
    if pkg is None:
        raise BridgeRPCError(
            ErrorCode.NODE_DEFINITION_NOT_FOUND,
            "NODE_DEFINITION_NOT_FOUND",
            f"Failed to load builtin package '{rel_pkg}'.",
        )

    resource = pkg.findResourceFromUrl(graph_url)
    if resource is None:
        raise BridgeRPCError(
            ErrorCode.NODE_DEFINITION_NOT_FOUND,
            "NODE_DEFINITION_NOT_FOUND",
            f"Resource '{graph_url}' not found inside package '{rel_pkg}'.",
        )
    return resource


def _find_output_pin_id(node: Any, pin_id: Optional[str], prop_cat: Any) -> str:
    props = list(node.getProperties(prop_cat.Output) or [])
    if not props and hasattr(node, "getDefinition"):
        defn = node.getDefinition()
        if defn is not None:
            props = list(defn.getProperties(prop_cat.Output) or [])
    if not props:
        raise BridgeRPCError(
            ErrorCode.PROPERTY_NOT_FOUND,
            "PROPERTY_NOT_FOUND",
            f"Node '{node.getIdentifier()}' has no output pins.",
        )
    if pin_id is None:
        if len(props) == 1:
            return str(props[0].getId())
        raise BridgeRPCError(
            ErrorCode.PROPERTY_NOT_FOUND,
            "PROPERTY_NOT_FOUND",
            f"Node '{node.getIdentifier()}' has multiple output pins; specify 'from_pin' explicitly.",
            data={"available_outputs": [str(p.getId()) for p in props]},
        )
    for p in props:
        if str(p.getId()) == pin_id:
            return pin_id
    raise BridgeRPCError(
        ErrorCode.PROPERTY_NOT_FOUND,
        "PROPERTY_NOT_FOUND",
        f"Output pin '{pin_id}' not found on node '{node.getIdentifier()}'.",
        data={"available_outputs": [str(p.getId()) for p in props]},
    )


def _find_connectable_input_prop(node: Any, pin_id: str, prop_cat: Any) -> Any:
    prop = node.getPropertyFromId(pin_id, prop_cat.Input)
    if prop is None:
        available = [
            str(p.getId())
            for p in list(node.getProperties(prop_cat.Input) or [])
            if hasattr(p, "isConnectable") and p.isConnectable()
        ]
        raise BridgeRPCError(
            ErrorCode.PROPERTY_NOT_FOUND,
            "PROPERTY_NOT_FOUND",
            f"Input pin '{pin_id}' not found on node '{node.getIdentifier()}'.",
            data={"available_inputs": available},
        )
    if hasattr(prop, "isConnectable") and not prop.isConnectable():
        raise BridgeRPCError(
            ErrorCode.PIN_TYPE_MISMATCH,
            "PIN_TYPE_MISMATCH",
            f"Input property '{pin_id}' on node '{node.getIdentifier()}' is a parameter, not a connectable pin.",
        )
    return prop


def _invalid(message):
    return BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", message)


def _batch(params, key, required):
    items = params.get(key)
    if not isinstance(items, list) or not 1 <= len(items) <= 512:
        raise _invalid(f"{key} must contain 1 to 512 entries")
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k] for k in required):
            raise _invalid(f"{key}[{index}] requires non-empty string fields: {', '.join(required)}")
    return items


def _edge_json(src, out, dst, pin):
    return {
        "from_node": str(src.getIdentifier()),
        "from_pin": out,
        "to_node": str(dst.getIdentifier()),
        "to_pin": pin,
    }


def _disconnect(conn, edge, cat):
    # On 15.1 the reversed wrapper returned by the input cannot disconnect.
    if conn.getOutputProperty().getCategory() == cat.Input:
        src, out, _, _ = edge
        prop = src.getPropertyFromId(out, cat.Output)
        target = _edge_json(*edge)
        for candidate in src.getPropertyConnections(prop):
            if _edge_json(*connection_endpoints(candidate)) == target:
                candidate.disconnect()
                return
        raise _invalid("Connection no longer present on source pin")
    conn.disconnect()


def _connect(src, out, dst, pin):
    conn = src.newPropertyConnectionFromId(out, dst, pin)
    if conn is None:
        raise BridgeRPCError(
            ErrorCode.PIN_TYPE_MISMATCH, "PIN_TYPE_MISMATCH", f"Designer rejected connection {out} -> {pin}"
        )
    return conn


class NodeHandlers:
    def __init__(
        self,
        *,
        instance_id: str,
        env: SDEnv,
        handles: HandleRegistry,
        codec: SDValueCodec,
    ) -> None:
        self.instance_id = instance_id
        self.env = env
        self.handles = handles
        self.codec = codec

    def _target(self, params, *, edges=None):
        graph_id = params.get("graph_id")
        if not isinstance(graph_id, str) or not graph_id:
            raise _invalid("Writes require an explicit graph_id.")
        gid, graph = self.handles.resolve_graph(graph_id, user_only=True)
        if gid in self.handles.needs_review:
            raise BridgeRPCError(
                ErrorCode.RECOVERY_INCOMPLETE,
                "RECOVERY_INCOMPLETE",
                "Read sd_get_graph_summary before editing after incomplete recovery.",
            )
        revision = self._revision(gid, graph, edges=edges)
        verify_expected_revision(
            revision, params.get("expected_revision"), conflict_policy=params.get("conflict_policy", "strict")
        )
        return gid, graph, revision

    def _revision(self, gid, graph, *, edges=None):
        return compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec, edges_out=edges)

    @contextmanager
    def _edit(self, label, gid, graph, before):
        """Run inverse actions before committing the host history group."""
        inverse = []
        errors = []
        try:
            with self.env.undo_group(label):
                try:
                    yield inverse
                except SDK_ERRORS:
                    for action in reversed(inverse):
                        try:
                            action()
                        except SDK_ERRORS as error:
                            errors.append(str(error))
                    raise
        except SDK_ERRORS as exc:
            try:
                restored = self._revision(gid, graph) == before and not errors
            except SDK_ERRORS as error:
                errors.append(str(error))
                restored = False
            data = {"rolled_back": restored, "recovery": "restored" if restored else "partial"}
            if not restored:
                self.handles.needs_review.add(gid)
                data.update(
                    graph_id=gid,
                    compensation_errors=errors,
                    suggestion="Read sd_get_graph_summary to review residual changes.",
                )
                raise BridgeRPCError(
                    ErrorCode.RECOVERY_INCOMPLETE,
                    "RECOVERY_INCOMPLETE",
                    f"{label} failed and could not be fully restored: {exc}",
                    data=data,
                ) from exc
            if isinstance(exc, BridgeRPCError):
                exc.data.update(data)
                raise
            raise BridgeRPCError(
                ErrorCode.INTERNAL_ERROR, "INTERNAL_ERROR", f"{label} failed: {exc}", data=data
            ) from exc

    def create_node(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("type_uri")
        if not isinstance(uri, str) or not uri.startswith(("sbs::compositing::", "library://builtin/")):
            raise _invalid("Expected an atomic or builtin node type_uri.")
        pos = params.get("position")
        if pos is not None and (
            not isinstance(pos, (list, tuple))
            or len(pos) != 2
            or any(type(x) not in (int, float) or not math.isfinite(x) for x in pos)
        ):
            raise _invalid("position must be two finite coordinates")
        gid, graph, before = self._target(params)
        resource = None
        if uri.startswith("library://"):
            resource = _resolve_library_resource(self.env, uri)
            # Loading another package can enter a nested event loop.
            gid, graph, before = self._target(params)
        cat = self.env.get_property_category()
        with self._edit(f"MCP: Create Node {uri}", gid, graph, before) as inverse:
            node = graph.newInstanceNode(resource) if resource is not None else graph.newNode(uri)
            if node is None:
                raise BridgeRPCError(
                    ErrorCode.NODE_DEFINITION_NOT_FOUND,
                    "NODE_DEFINITION_NOT_FOUND",
                    f"Designer failed to instantiate {uri!r}.",
                )
            inverse.append(partial(graph.deleteNode, node))
            if pos is not None:
                node.setPosition(self.env.make_float2(*pos))
            if params.get("params") or params.get("annotations"):
                self._apply_updates(node, params, graph, None)
            result = {
                "node_id": str(node.getIdentifier()),
                "type_uri": uri,
                "input_pins": [str(p.getId()) for p in node.getProperties(cat.Input) if p.isConnectable()],
                "output_pins": [str(p.getId()) for p in node.getProperties(cat.Output)],
                "warnings": [],
            }
        return self._result(gid, graph, **result)

    def _result(self, gid, graph, **fields):
        return {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "revision": self._revision(gid, graph),
            **fields,
        }

    def connect_nodes(self, params: dict[str, Any]) -> dict[str, Any]:
        items = _batch(params, "connections", ("from_node", "to_node", "to_pin"))
        replace = params.get("replace", False)
        if type(replace) is not bool:
            raise _invalid("replace must be a boolean")
        edges = []
        gid, graph, before = self._target(params, edges=edges)
        cat = self.env.get_property_category()
        plan = []
        targets = set()
        for item in items:
            src = _get_node_or_error(graph, item["from_node"])
            dst = _get_node_or_error(graph, item["to_node"])
            out = _find_output_pin_id(src, item.get("from_pin"), cat)
            pin = item["to_pin"]
            prop = _find_connectable_input_prop(dst, pin, cat)
            key = (str(dst.getIdentifier()), pin)
            if key in targets:
                raise _invalid("Each destination input may appear only once per batch.")
            targets.add(key)
            existing = list(dst.getPropertyConnections(prop) or [])
            if existing and not replace:
                raise BridgeRPCError(
                    ErrorCode.PIN_TYPE_MISMATCH,
                    "PIN_TYPE_MISMATCH",
                    f"Input {key} is occupied. Specify replace=true to replace it.",
                )
            plan.append((src, out, dst, pin, [(c, connection_endpoints(c)) for c in existing]))

        # Validate the final graph, excluding edges being replaced. Use the same
        # snapshot that supplied the revision instead of rewalking Designer.
        dependencies = {}
        for source, _, dest, pin in edges:
            if (dest, pin) not in targets:
                dependencies.setdefault(dest, set()).add(source)
        for src, _, dst, _, _ in plan:
            dependencies.setdefault(str(dst.getIdentifier()), set()).add(str(src.getIdentifier()))
        try:
            TopologicalSorter(dependencies).prepare()
        except CycleError as exc:
            raise _invalid("Connection batch would introduce a cycle.") from exc

        connected = []
        with self._edit("MCP: Connect Nodes", gid, graph, before) as inverse:
            # Remove all replaced edges first to avoid transient cycles.
            for *_, old in plan:
                for conn, edge in old:
                    _disconnect(conn, edge, cat)
                    inverse.append(partial(_connect, *edge))
            for src, out, dst, pin, _ in plan:
                conn = _connect(src, out, dst, pin)
                inverse.append(conn.disconnect)
                connected.append(_edge_json(src, out, dst, pin))
        return self._result(gid, graph, connected=connected)

    def disconnect_nodes(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = params.get("mode", "single")
        if mode not in ("single", "all"):
            raise _invalid("mode must be single or all")
        fields = (
            ("from_node", "from_pin", "to_node", "to_pin")
            if mode == "single"
            else ("node_id", "pin_id", "direction")
        )
        items = _batch(params, "connections", fields)
        gid, graph, before = self._target(params)
        cat = self.env.get_property_category()
        plan = {}
        for item in items:
            if mode == "single":
                node = _get_node_or_error(graph, item["to_node"])
                prop = _find_connectable_input_prop(node, item["to_pin"], cat)
            else:
                node = _get_node_or_error(graph, item["node_id"])
                direction = item["direction"]
                if direction not in ("input", "output"):
                    raise _invalid("direction must be input or output")
                prop = node.getPropertyFromId(
                    item["pin_id"], cat.Input if direction == "input" else cat.Output
                )
                if prop is None:
                    raise BridgeRPCError(ErrorCode.PROPERTY_NOT_FOUND, "PROPERTY_NOT_FOUND", "Unknown pin")
            matches = 0
            for conn in node.getPropertyConnections(prop) or []:
                edge = connection_endpoints(conn)
                summary = _edge_json(*edge)
                if mode == "single" and any(item[k] != v for k, v in summary.items()):
                    continue
                matches += 1
                # Selecting both ends in all mode must not remove an edge twice.
                plan[tuple(summary.values())] = (conn, edge, summary)
            if mode == "single" and matches != 1:
                raise BridgeRPCError(
                    ErrorCode.PROPERTY_NOT_FOUND,
                    "PROPERTY_NOT_FOUND",
                    f"Expected one matching edge, found {matches}.",
                )
        with self._edit("MCP: Disconnect Nodes", gid, graph, before) as inverse:
            for conn, edge, _ in plan.values():
                _disconnect(conn, edge, cat)
                inverse.append(partial(_connect, *edge))
        return self._result(
            gid,
            graph,
            mode=mode,
            disconnected_count=len(plan),
            disconnected=[entry[2] for entry in plan.values()],
        )

    def _apply_updates(self, node, item, graph, inverse):
        cat = self.env.get_property_category()
        params, modes, annotations = (item.get(k, {}) for k in ("params", "inheritance", "annotations"))
        if not all(isinstance(d, dict) for d in (params, modes, annotations)):
            raise _invalid("params, inheritance and annotations must be objects")
        if "$outputsize" in modes:
            raise _invalid("Set $outputsize mode and value together in params.")
        applied = {"params": {}, "inheritance": {}, "annotations": {}}

        def writable(pid, category):
            prop = node.getPropertyFromId(pid, category)
            if prop is None:
                raise BridgeRPCError(
                    ErrorCode.PROPERTY_NOT_FOUND,
                    "PROPERTY_NOT_FOUND",
                    f"Unknown {category.name} property {pid!r} on {node.getIdentifier()}",
                )
            if prop.isFunctionOnly() or (category == cat.Input and node.getPropertyGraph(prop) is not None):
                raise BridgeRPCError(
                    ErrorCode.FUNCTION_ONLY,
                    "FUNCTION_ONLY",
                    f"Cannot replace function-controlled property {pid!r}",
                )
            if prop.isReadOnly() or (category == cat.Input and prop.isConnectable()):
                raise BridgeRPCError(
                    ErrorCode.PERMISSION_DENIED,
                    "PERMISSION_DENIED",
                    f"Property {pid!r} is read-only or requires a connection",
                )
            return prop

        def assign(setter, prop, value, *, inheritance=False):
            pid = prop.getId()
            if inverse is not None:
                old = node.getPropertyInheritanceMethod(prop) if inheritance else node.getPropertyValue(prop)
                if old is None:
                    raise BridgeRPCError(
                        ErrorCode.UNSUPPORTED_CAPABILITY,
                        "UNSUPPORTED_CAPABILITY",
                        f"Cannot snapshot {pid!r} for recovery",
                    )
                inverse.append(partial(setter, pid, old))
            setter(pid, value)

        for pid in dict.fromkeys((*modes, *params)):
            prop = writable(pid, cat.Input)
            mode = modes.get(pid)
            value = params.get(pid)
            if pid == "$outputsize":
                mode, pair = parse_outputsize_spec(value, parent_size=parent_size(graph))
                value = list(pair)
            if mode is not None:
                assign(
                    node.setInputPropertyInheritanceMethodFromId,
                    prop,
                    normalize_inheritance_mode(self.env, mode),
                    inheritance=True,
                )
                applied["inheritance"][pid] = inheritance_to_name(node.getPropertyInheritanceMethod(prop))
            if pid in params:
                assign(node.setInputPropertyValueFromId, prop, self.codec.json_to_sd_value(prop, value))
                applied["params"][pid] = self.codec.sd_value_to_json(node.getPropertyValue(prop))

        for pid, value in annotations.items():
            prop = writable(pid, cat.Annotation)
            assign(node.setAnnotationPropertyValueFromId, prop, self.codec.json_to_sd_value(prop, value))
            applied["annotations"][pid] = self.codec.sd_value_to_json(node.getPropertyValue(prop))
        return applied

    def set_node_parameters(self, params: dict[str, Any]) -> dict[str, Any]:
        items = _batch(params, "updates", ("node_id",))
        gid, graph, before = self._target(params)
        targets = [(_get_node_or_error(graph, item["node_id"]), item) for item in items]
        results = []
        with self._edit("MCP: Set Node Parameters", gid, graph, before) as inverse:
            for node, item in targets:
                applied = self._apply_updates(node, item, graph, inverse)
                results.append({"node_id": str(node.getIdentifier()), **applied})
        return self._result(gid, graph, updated=results, warnings=[])

    def compute_graph(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        max_preview_size = int(params.get("max_preview_size") or 2048)

        gid, graph = self.handles.resolve_graph(graph_id)
        check_compute_budget(graph, max_preview_size, self.env, self.codec)
        warnings: list[str] = []

        t0 = time.monotonic()
        try:
            graph.compute()
        except SDK_ERRORS as exc:
            raise BridgeRPCError(
                ErrorCode.COMPUTE_FAILED,
                "COMPUTE_FAILED",
                f"SDSBSCompGraph.compute() failed: {exc}",
            ) from exc
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        rev = compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec)

        return {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "revision": rev,
            "elapsed_ms": elapsed_ms,
            "warnings": warnings,
            "note": "SDSBSCompGraph.compute() updates graph outputs synchronously; UI viewport refresh is not guaranteed.",
        }
