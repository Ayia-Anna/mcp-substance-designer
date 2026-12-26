from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Any, Optional

from ..catalog.index import NodeCatalog
from ..catalog.atomic_nodes import atomic_params, canonical_keys, canonical_pin, canonical_uri
from ..layout.dag_layout import (
    DEFAULT_NODE_HEIGHT,
    DEFAULT_NODE_WIDTH,
    LayoutCycleError,
    compute_dag_layout,
    compute_frame_bbox,
    estimate_node_size,
)

MAX_BATCH_NODES = 256
MAX_BATCH_CONNECTIONS = 512
MAX_OUTPUT_RESOLUTION = 4096


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def _split_endpoint(endpoint: str) -> tuple[str, Optional[str]]:
    """Parse 'ref.pin', 'ref', or 'existing:1049203.output'."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError(f"Invalid endpoint string: {endpoint!r}")
    s = endpoint.strip()
    if s.startswith("existing:"):
        rest = s[len("existing:") :]
        if "." in rest:
            nid, pin = rest.split(".", 1)
            return f"existing:{nid}", pin
        return f"existing:{rest}", None
    if "." in s:
        ref, pin = s.split(".", 1)
        return ref, pin
    return s, None


def _pair(value: Any, *, positive: bool = False) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(type(v) in (float, int) and -1e9 <= v <= 1e9 and (not positive or v > 0) for v in value)
    )


def _validate_outputsize(spec: Any, conflicts: list[str], node_ref: str) -> None:
    if not isinstance(spec, dict) or "mode" not in spec or "value" not in spec:
        conflicts.append(
            f"Node '{node_ref}' $outputsize must be {{'mode': 'absolute'|'relative_to_parent'|'relative_to_input', 'value': [w, h]}}."
        )
        return
    mode = str(spec["mode"]).strip().lower()
    val = spec["value"]
    if mode not in ("absolute", "relative_to_parent", "relative_to_input"):
        conflicts.append(f"Node '{node_ref}' has unsupported $outputsize mode {mode!r}.")
        return
    if not isinstance(val, list) or len(val) != 2 or any(type(v) is not int for v in val):
        conflicts.append(f"Node '{node_ref}' $outputsize value must be two integers.")
        return
    if mode == "absolute":
        for axis in val:
            if not _is_power_of_two(axis) or axis > MAX_OUTPUT_RESOLUTION:
                conflicts.append(
                    f"Node '{node_ref}' $outputsize absolute axis {axis} must be a power of 2 <= {MAX_OUTPUT_RESOLUTION}."
                )
    else:
        if mode == "relative_to_input" and max(val) > 0:
            conflicts.append(f"Node {node_ref!r} cannot verify positive relative_to_input offsets.")
        if any(v < -8 or v > 4 for v in val):
            conflicts.append(
                f"Node '{node_ref}' $outputsize relative offset {val} outside safe bounds [-8, 4]."
            )


def compile_batch_plan(
    *,
    nodes: list[dict[str, Any]],
    connections: list[dict[str, Any]],
    graph_summary: dict[str, Any],
    catalog: NodeCatalog,
    frame: Optional[dict[str, Any]] = None,
    comments: Optional[list[dict[str, Any]]] = None,
    auto_layout: bool = True,
    auto_convert_channels: bool = False,
    undo_label: str = "MCP: Build Graph Batch",
    measured_bboxes: Optional[dict[str, list[float]]] = None,
) -> dict[str, Any]:
    """Validate and compile a declarative Graph DSL batch purely read-only.

    Used both for `dry_run=True` preflight reports and for compiling the final
    RPC payload sent to `graph.build_batch` when `dry_run=False`.
    """
    conflicts: list[str] = []
    warnings: list[str] = []
    unverified_items: list[str] = []
    planned_conversions: list[dict[str, str]] = []

    if not isinstance(nodes, list) or not 1 <= len(nodes) <= MAX_BATCH_NODES:
        conflicts.append(f"nodes must contain 1 to {MAX_BATCH_NODES} entries.")
        nodes = []
    if not isinstance(connections, list) or len(connections) > MAX_BATCH_CONNECTIONS:
        conflicts.append(f"connections must contain at most {MAX_BATCH_CONNECTIONS} entries.")
        connections = []

    existing_nodes_by_id = {str(n["node_id"]): n for n in graph_summary.get("nodes", [])}
    occupied_existing_inputs = {
        (str(c["to_node"]), str(c["to_pin"])) for c in graph_summary.get("connections", [])
    }

    # 1. Validate node specs against catalog
    seen_refs: set[str] = set()
    node_schemas: dict[str, Optional[dict[str, Any]]] = {}
    compiled_nodes: list[dict[str, Any]] = []

    for idx, spec in enumerate(nodes):
        if not isinstance(spec, dict):
            conflicts.append(f"nodes[{idx}] must be an object.")
            continue
        ref = spec.get("ref")
        uri = spec.get("type")
        if not isinstance(ref, str) or not ref.strip():
            conflicts.append(f"nodes[{idx}] missing non-empty 'ref'.")
            continue
        if "." in ref or ref != ref.strip():
            conflicts.append(f"Ambiguous node ref {ref!r}: remove dots and surrounding whitespace.")
            continue
        if ref.startswith("existing:"):
            conflicts.append(f"Node ref '{ref}' cannot start with reserved prefix 'existing:'.")
            continue
        if ref in seen_refs:
            conflicts.append(f"Duplicate node ref '{ref}' in batch.")
            continue
        seen_refs.add(ref)

        if not isinstance(uri, str) or not uri.startswith(("sbs::compositing::", "library://builtin/")):
            conflicts.append(
                f"Node '{ref}' has unsupported type URI {uri!r}. Expected 'sbs::compositing::*' or 'library://builtin/<pkg.sbs>#<graph>'."
            )
            continue

        uri = canonical_uri(uri)
        schema = catalog.get_entry(uri)
        node_schemas[ref] = schema
        if schema is None:
            if uri.startswith("sbs::compositing::"):
                conflicts.append(f"Unknown atomic node definition '{uri}' on ref '{ref}'.")
            else:
                unverified_items.append(
                    f"Node '{ref}' ({uri}) not found in local catalog cache; run sd_refresh_node_catalog or sd_inspect_node_schema."
                )

        # Validate params
        if any(not isinstance(spec.get(k, {}), dict) for k in ("annotations", "inheritance")):
            conflicts.append(f"Node {ref!r} annotations and inheritance must be objects.")
            continue
        p_dict = spec.get("params", {})
        if not isinstance(p_dict, dict):
            conflicts.append(f"Node '{ref}' params must be an object.")
            p_dict = {}
        try:
            p_dict = atomic_params(uri, p_dict)
            inheritance = canonical_keys(uri, spec.get("inheritance", {}))
        except ValueError as exc:
            conflicts.append(f"Node '{ref}': {exc}")
            continue
        if "$outputsize" in p_dict:
            _validate_outputsize(p_dict["$outputsize"], conflicts, ref)

        if schema is not None:
            known_params = {p["id"]: p for p in schema.get("inputs", []) if not p.get("connectable")}
            known_pins = {p["id"] for p in schema.get("inputs", []) if p.get("connectable")}
            for pid in p_dict:
                if pid.startswith("$"):
                    continue
                if pid in known_pins:
                    conflicts.append(
                        f"Node '{ref}' param '{pid}' is a connectable pin, not a scalar parameter."
                    )
                elif known_params and pid not in known_params:
                    warnings.append(
                        f"Node '{ref}' param '{pid}' not listed in catalog schema for '{uri}' (verify exact case)."
                    )

        pos = spec.get("position")
        if pos is not None and not _pair(pos):
            conflicts.append(f"Node {ref!r} position must be two finite coordinates.")
            continue

        compiled_nodes.append(
            {
                "ref": ref,
                "type": uri,
                "params": dict(p_dict),
                "inheritance": inheritance,
                "annotations": dict(spec.get("annotations") or {}),
                **({"position": [float(pos[0]), float(pos[1])]} if pos is not None else {}),
            }
        )

    # 2. Validate & resolve connections (+ optional channel auto-conversion)
    compiled_connections: list[dict[str, Any]] = []
    batch_occupied_targets: set[tuple[str, str]] = set()
    auto_conv_seq = 0

    for idx, c in enumerate(connections):
        if not isinstance(c, dict):
            conflicts.append(f"connections[{idx}] must be an object.")
            continue
        try:
            if "from" in c and "to" in c:
                from_ref, from_pin = _split_endpoint(c["from"])
                to_ref, to_pin = _split_endpoint(c["to"])
            else:
                from_ref = str(c["from_node"])
                from_pin = c.get("from_pin")
                to_ref = str(c["to_node"])
                to_pin = str(c["to_pin"])
        except (KeyError, ValueError) as exc:
            conflicts.append(f"connections[{idx}] invalid endpoint: {exc}")
            continue

        if not to_pin:
            conflicts.append(f"connections[{idx}] destination '{to_ref}' must include an explicit input pin.")
            continue

        # Verify source exists
        src_channel = "any"
        if from_ref.startswith("existing:"):
            ex_id = from_ref[len("existing:") :]
            if ex_id not in existing_nodes_by_id:
                conflicts.append(f"connections[{idx}] references unknown existing source node '{ex_id}'.")
                continue
            ex_def = existing_nodes_by_id[ex_id].get("definition_id", "")
            src_schema = catalog.get_entry(ex_def)
        else:
            if from_ref not in seen_refs:
                conflicts.append(f"connections[{idx}] references unknown source ref '{from_ref}'.")
                continue
            src_schema = node_schemas.get(from_ref)

        if src_schema is not None:
            if from_pin is not None:
                from_pin = canonical_pin(src_schema["type_uri"], from_pin, output=True)
            outs = src_schema.get("outputs", [])
            if not outs:
                conflicts.append(f"connections[{idx}] source {from_ref!r} has no outputs.")
                continue
            if from_pin is None:
                if len(outs) == 1:
                    from_pin = outs[0]["id"]
                    src_channel = outs[0].get("channel", "any")
                elif len(outs) > 1:
                    conflicts.append(
                        f"connections[{idx}] source '{from_ref}' has multiple outputs {[o['id'] for o in outs]}; specify pin explicitly."
                    )
                    continue
            else:
                matched_out = next((o for o in outs if o["id"] == from_pin), None)
                if matched_out is None and outs:
                    conflicts.append(
                        f"connections[{idx}] output pin '{from_pin}' not found on '{from_ref}' (available: {[o['id'] for o in outs]})."
                    )
                    continue
                if matched_out is not None:
                    src_channel = matched_out.get("channel", "any")

        # Verify target exists & isn't occupied
        dst_channel = "any"
        if to_ref.startswith("existing:"):
            ex_id = to_ref[len("existing:") :]
            if ex_id not in existing_nodes_by_id:
                conflicts.append(f"connections[{idx}] references unknown existing target node '{ex_id}'.")
                continue
            ex_def = existing_nodes_by_id[ex_id].get("definition_id", "")
            to_pin = canonical_pin(ex_def, to_pin)
            if (ex_id, to_pin) in occupied_existing_inputs:
                conflicts.append(
                    f"connections[{idx}] target '{ex_id}.{to_pin}' is already connected; batch build refuses overwriting existing connections."
                )
                continue
            dst_schema = catalog.get_entry(ex_def)
        else:
            if to_ref not in seen_refs:
                conflicts.append(f"connections[{idx}] references unknown target ref '{to_ref}'.")
                continue
            dst_schema = node_schemas.get(to_ref)
            if dst_schema is not None:
                to_pin = canonical_pin(dst_schema["type_uri"], to_pin)

        if (to_ref, to_pin) in batch_occupied_targets:
            conflicts.append(f"connections[{idx}] duplicate target input '{to_ref}.{to_pin}'.")
            continue
        batch_occupied_targets.add((to_ref, to_pin))

        if dst_schema is not None:
            conn_ins = [p for p in dst_schema.get("inputs", []) if p.get("connectable")]
            matched_in = next((p for p in conn_ins if p["id"] == to_pin), None)
            if matched_in is None:
                conflicts.append(
                    f"connections[{idx}] input pin '{to_pin}' not found on '{to_ref}' (available: {[p['id'] for p in conn_ins]})."
                )
                continue
            if matched_in is not None:
                dst_channel = matched_in.get("channel", "any")

        # Channel compatibility check (Color -> Grayscale mismatch)
        if src_channel == "color" and dst_channel == "grayscale":
            if auto_convert_channels:
                auto_conv_seq += 1
                conv_ref = f"__autoconv_{auto_conv_seq}"
                while conv_ref in seen_refs:
                    auto_conv_seq += 1
                    conv_ref = f"__autoconv_{auto_conv_seq}"
                seen_refs.add(conv_ref)
                node_schemas[conv_ref] = catalog.get_entry("sbs::compositing::grayscaleconversion")
                compiled_nodes.append(
                    {
                        "ref": conv_ref,
                        "type": "sbs::compositing::grayscaleconversion",
                        "params": {},
                        "inheritance": {},
                        "annotations": {},
                    }
                )
                compiled_connections.append(
                    {
                        "from_ref": from_ref,
                        "from_pin": from_pin,
                        "to_ref": conv_ref,
                        "to_pin": "input1",
                    }
                )
                compiled_connections.append(
                    {
                        "from_ref": conv_ref,
                        "from_pin": "unique_filter_output",
                        "to_ref": to_ref,
                        "to_pin": to_pin,
                    }
                )
                planned_conversions.append(
                    {
                        "inserted_ref": conv_ref,
                        "type": "sbs::compositing::grayscaleconversion",
                        "between": f"{from_ref}.{from_pin or '*'} -> {to_ref}.{to_pin}",
                    }
                )
                warnings.append(
                    f"Auto-inserted grayscaleconversion '{conv_ref}' for Color->Grayscale edge {from_ref} -> {to_ref}.{to_pin}."
                )
                continue
            else:
                conflicts.append(
                    f"PIN_TYPE_MISMATCH: Color output '{from_ref}.{from_pin or '*'}' cannot connect directly to Grayscale input '{to_ref}.{to_pin}' (insert grayscaleconversion or set auto_convert_channels=true)."
                )
                continue

        compiled_connections.append(
            {
                "from_ref": from_ref,
                "from_pin": from_pin,
                "to_ref": to_ref,
                "to_pin": to_pin,
            }
        )

    if len(compiled_nodes) > MAX_BATCH_NODES or len(compiled_connections) > MAX_BATCH_CONNECTIONS:
        conflicts.append("Batch exceeds node or edge budget after channel conversion.")
    if frame is not None:
        if not isinstance(frame, dict) or any(
            key in frame and not _pair(frame[key], positive=key == "size") for key in ("position", "size")
        ):
            conflicts.append("Invalid frame position or size.")
    if comments is not None and (not isinstance(comments, list) or len(comments) > 256):
        conflicts.append("comments must be a list of at most 256 items.")
        comments = []
    for idx, comment in enumerate(comments or []):
        if not isinstance(comment, dict) or ("position" in comment and not _pair(comment["position"])):
            conflicts.append(f"Invalid comments[{idx}] object or position.")
            continue
        parent = comment.get("parent_ref")
        if parent is not None and not (
            isinstance(parent, str)
            and (
                parent in seen_refs or (parent.startswith("existing:") and parent[9:] in existing_nodes_by_id)
            )
        ):
            conflicts.append(f"Unknown comments[{idx}] parent_ref {parent!r}.")

    # 3. Cycle detection across existing + batch edges
    deps: dict[str, set[str]] = {}
    for c in graph_summary.get("connections", []):
        deps.setdefault(f"existing:{c['to_node']}", set()).add(f"existing:{c['from_node']}")
    for c in compiled_connections:
        deps.setdefault(str(c["to_ref"]), set()).add(str(c["from_ref"]))
    try:
        TopologicalSorter(deps).prepare()
    except CycleError as exc:
        conflicts.append(f"Cycle detected in batch connections: {exc.args[1] if len(exc.args) > 1 else exc}")

    # 4. Auto-layout computation for batch nodes (+ frame bbox)
    layout_info: Optional[dict[str, Any]] = None
    compiled_frame: Optional[dict[str, Any]] = dict(frame) if isinstance(frame, dict) else None
    if auto_layout and compiled_nodes and not conflicts:
        # Treat existing graph nodes as fixed obstacles so batch doesn't overlap them
        obstacles: list[tuple[float, float, float, float]] = []
        mb = measured_bboxes or {}
        for ex in graph_summary.get("nodes", []):
            nid = str(ex["node_id"])
            if nid in mb and len(mb[nid]) == 4:
                obstacles.append(tuple(float(v) for v in mb[nid]))  # type: ignore[arg-type]
            else:
                p = ex.get("position") or [0.0, 0.0]
                obstacles.append((float(p[0]), float(p[1]), DEFAULT_NODE_WIDTH, DEFAULT_NODE_HEIGHT))

        layout_nodes = []
        for n in compiled_nodes:
            sch = node_schemas.get(n["ref"])
            in_cnt = sum(1 for p in sch.get("inputs", []) if p.get("connectable")) if sch else 1
            out_cnt = len(sch.get("outputs", [])) if sch else 1
            layout_nodes.append(
                {
                    "id": n["ref"],
                    "is_output": n["type"] == "sbs::compositing::output",
                    "input_pin_count": max(1, in_cnt),
                    "output_pin_count": max(1, out_cnt),
                }
            )
        batch_edges = [
            (c["from_ref"], c["to_ref"])
            for c in compiled_connections
            if not c["from_ref"].startswith("existing:") and not c["to_ref"].startswith("existing:")
        ]
        try:
            pinned = {n["ref"]: n["position"] for n in compiled_nodes if "position" in n}
            for n in layout_nodes:
                if n["id"] in pinned:
                    obstacles.append((*pinned[n["id"]], *estimate_node_size(n)))
            layout_info = compute_dag_layout(
                layout_nodes,
                batch_edges,
                fixed_obstacles=obstacles,
            )
            for n in compiled_nodes:
                if "position" in n:
                    layout_info["positions"][n["ref"]] = n["position"]
                else:
                    n["position"] = layout_info["positions"][n["ref"]]
            if compiled_frame is not None and "position" not in compiled_frame:
                fpos, fsize = compute_frame_bbox(layout_info["positions"], layout_info["sizes"])
                compiled_frame["position"] = fpos
                compiled_frame["size"] = fsize
        except LayoutCycleError as exc:
            conflicts.append(str(exc))

    compiled_comments = list(comments or [])
    valid = len(conflicts) == 0

    return {
        "valid": valid,
        "revision": graph_summary.get("revision"),
        "graph_id": graph_summary.get("graph_id"),
        "planned_nodes_count": len(compiled_nodes),
        "planned_connections_count": len(compiled_connections),
        "planned_conversions": planned_conversions,
        "conflicts": conflicts,
        "warnings": warnings,
        "unverified_items": unverified_items,
        "layout_size_source": layout_info["size_source"] if layout_info else None,
        "compiled_payload": {
            "graph_id": graph_summary.get("graph_id"),
            "undo_label": undo_label,
            "nodes": compiled_nodes,
            "connections": compiled_connections,
            "frame": compiled_frame,
            "comments": compiled_comments,
        }
        if valid
        else None,
    }
