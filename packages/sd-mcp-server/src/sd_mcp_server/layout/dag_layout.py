from __future__ import annotations

import math
from graphlib import CycleError, TopologicalSorter
from typing import Any, Optional

GRID_FIRST_LEVEL = 96.0
GRID_SECOND_LEVEL = 32.0
DEFAULT_NODE_WIDTH = 128.0
DEFAULT_NODE_HEIGHT = 128.0


class LayoutCycleError(ValueError):
    """Raised when the target subgraph contains a directed cycle."""


def _snap(value: float, grid: float) -> float:
    if grid <= 0:
        return round(value, 2)
    return round(round(value / grid) * grid, 2)


def estimate_node_size(node_meta: dict[str, Any]) -> tuple[float, float]:
    pin_count = max(
        int(node_meta.get("input_pin_count", 1)),
        int(node_meta.get("output_pin_count", 1)),
    )
    height = max(DEFAULT_NODE_HEIGHT, 96.0 + 24.0 * pin_count)
    return (DEFAULT_NODE_WIDTH, height)


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    margin: float = 16.0,
) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (
        (ax + aw + margin) <= bx
        or (bx + bw + margin) <= ax
        or (ay + ah + margin) <= by
        or (by + bh + margin) <= ay
    )


def _free_y(x, y, w, h, boxes, grid):
    # Moving down past a colliding box permanently excludes that box.
    while True:
        bottom = max((b[1] + b[3] + 16 for b in boxes if _boxes_overlap((x, y, w, h), b)), default=None)
        if bottom is None:
            return y
        next_y = math.ceil(bottom / grid) * grid if grid > 0 else bottom
        if next_y <= y:
            raise ValueError("Obstacle exceeds coordinate precision")
        y = next_y


def compute_dag_layout(
    nodes: list[dict[str, Any]],
    edges: list[tuple[str, str]],
    *,
    measured_bboxes: Optional[dict[str, list[float]]] = None,
    fixed_obstacles: Optional[list[tuple[float, float, float, float]]] = None,
    spacing_x: float = 260.0,
    spacing_y: float = 220.0,
    origin: tuple[float, float] = (0.0, 0.0),
    snap_grid: float = GRID_SECOND_LEVEL,
) -> dict[str, Any]:
    """Compute non-overlapping left-to-right Sugiyama DAG coordinates.

    Rejects cycles instead of deleting edges. Aligns terminal output nodes to the
    rightmost layer, applies barycenter crossing reduction, snaps to Designer's
    grid, and avoids overlapping fixed obstacle bounding boxes.
    """
    if not nodes:
        return {"positions": {}, "sizes": {}, "size_source": "estimated", "layers": {}}

    measured = measured_bboxes or {}
    obstacles = list(fixed_obstacles or [])
    node_map = {str(n["id"]): n for n in nodes}
    node_ids = sorted(node_map.keys())
    node_set = set(node_ids)

    # Filter edges to target subgraph
    parents: dict[str, set[str]] = {nid: set() for nid in node_ids}
    children: dict[str, set[str]] = {nid: set() for nid in node_ids}
    for src, dst in edges:
        if src in node_set and dst in node_set:
            if src == dst:
                raise LayoutCycleError(f"Self-loop detected on node '{src}'")
            parents[dst].add(src)
            children[src].add(dst)

    # Strict cycle check via TopologicalSorter
    try:
        topo_order = list(TopologicalSorter(parents).static_order())
    except CycleError as exc:
        raise LayoutCycleError(
            f"Cycle detected in graph layout: {exc.args[1] if len(exc.args) > 1 else exc}"
        ) from exc

    # Separate isolated nodes from connected DAG nodes
    connected_ids = [nid for nid in topo_order if parents[nid] or children[nid]]
    isolated_ids = [nid for nid in node_ids if not parents[nid] and not children[nid]]

    # 1. Longest-path layer assignment
    layers: dict[str, int] = {}
    for nid in connected_ids:
        if not parents[nid]:
            layers[nid] = 0
        else:
            layers[nid] = max(layers[p] for p in parents[nid]) + 1

    max_layer = max(layers.values(), default=0)
    # Align terminal Output nodes to rightmost column
    for nid in connected_ids:
        if not children[nid] and node_map[nid].get("is_output"):
            layers[nid] = max_layer

    # Group nodes into columns
    columns: dict[int, list[str]] = {}
    for nid in connected_ids:
        columns.setdefault(layers[nid], []).append(nid)
    for col in columns.values():
        col.sort()

    # 2. Barycenter crossing reduction (4 forward/backward passes)
    sorted_layer_nums = sorted(columns.keys())
    for _ in range(4):
        # Forward pass (order by parent average index)
        for lnum in sorted_layer_nums[1:]:
            prev_col = columns.get(lnum - 1, [])
            pos_idx = {nid: i for i, nid in enumerate(prev_col)}
            col = columns[lnum]
            col.sort(
                key=lambda nid: (
                    sum(pos_idx[p] for p in parents[nid] if p in pos_idx)
                    / max(1, sum(1 for p in parents[nid] if p in pos_idx))
                    if any(p in pos_idx for p in parents[nid])
                    else 1e9,
                    nid,
                )
            )
        # Backward pass (order by child average index)
        for lnum in reversed(sorted_layer_nums[:-1]):
            next_col = columns.get(lnum + 1, [])
            pos_idx = {nid: i for i, nid in enumerate(next_col)}
            col = columns[lnum]
            col.sort(
                key=lambda nid: (
                    sum(pos_idx[c] for c in children[nid] if c in pos_idx)
                    / max(1, sum(1 for c in children[nid] if c in pos_idx))
                    if any(c in pos_idx for c in children[nid])
                    else 1e9,
                    nid,
                )
            )

    # 3. Node sizes (measured bbox or estimated)
    sizes: dict[str, tuple[float, float]] = {}
    measured_count = 0
    for nid in node_ids:
        bb = measured.get(nid)
        if bb is not None and len(bb) == 4 and bb[2] > 0 and bb[3] > 0:
            sizes[nid] = (float(bb[2]), float(bb[3]))
            measured_count += 1
        else:
            sizes[nid] = estimate_node_size(node_map[nid])

    if measured_count == len(node_ids):
        size_source = "measured"
    elif measured_count > 0:
        size_source = "mixed"
    else:
        size_source = "estimated"

    # 4. Coordinate assignment + collision avoidance
    positions: dict[str, list[float]] = {}
    placed_boxes: list[tuple[float, float, float, float]] = list(obstacles)

    col_x: dict[int, float] = {}
    cur_x = origin[0]
    for lnum in sorted_layer_nums:
        col_x[lnum] = _snap(cur_x, snap_grid)
        max_w = max((sizes[nid][0] for nid in columns[lnum]), default=DEFAULT_NODE_WIDTH)
        cur_x += max(spacing_x, max_w + 96.0)

    max_bottom_y = origin[1]
    for lnum in sorted_layer_nums:
        col = columns[lnum]
        # Center column vertically around parent barycenter or origin[1]
        cur_y = origin[1]
        for nid in col:
            w, h = sizes[nid]
            # Try centering around parents' Y if parents already placed
            parent_ys = [positions[p][1] for p in parents[nid] if p in positions]
            desired_y = (sum(parent_ys) / len(parent_ys)) if parent_ys else cur_y
            y = _snap(max(cur_y, desired_y), snap_grid)
            x = col_x[lnum]

            y = _free_y(x, y, w, h, placed_boxes, snap_grid)
            box = (x, y, w, h)
            positions[nid] = [x, y]
            placed_boxes.append(box)
            cur_y = y + max(spacing_y, h + 64.0)
            max_bottom_y = max(max_bottom_y, y + h)

    # Place isolated nodes neatly in a row below connected DAG
    if isolated_ids:
        iso_y = (
            _snap(max_bottom_y + max(spacing_y, 160.0), snap_grid)
            if connected_ids
            else _snap(origin[1], snap_grid)
        )
        iso_x = _snap(origin[0], snap_grid)
        for nid in isolated_ids:
            w, h = sizes[nid]
            layers[nid] = 0
            y = iso_y
            y = _free_y(iso_x, y, w, h, placed_boxes, snap_grid)
            box = (iso_x, y, w, h)
            positions[nid] = [iso_x, y]
            placed_boxes.append(box)
            iso_x = _snap(iso_x + max(spacing_x, w + 96.0), snap_grid)

    return {
        "positions": positions,
        "sizes": {nid: [round(w, 2), round(h, 2)] for nid, (w, h) in sizes.items()},
        "size_source": size_source,
        "layers": layers,
    }


def compute_frame_bbox(
    positions: dict[str, list[float]],
    sizes: dict[str, list[float]],
    *,
    padding_x: float = 64.0,
    padding_top: float = 96.0,
    padding_bottom: float = 64.0,
    snap_grid: float = GRID_SECOND_LEVEL,
) -> tuple[list[float], list[float]]:
    """Compute an enclosing frame (position, size) around laid-out nodes."""
    if not positions:
        return ([0.0, 0.0], [576.0, 384.0])
    min_x = min(p[0] for p in positions.values())
    min_y = min(p[1] for p in positions.values())
    max_x = max(
        positions[nid][0] + sizes.get(nid, [DEFAULT_NODE_WIDTH, DEFAULT_NODE_HEIGHT])[0] for nid in positions
    )
    max_y = max(
        positions[nid][1] + sizes.get(nid, [DEFAULT_NODE_WIDTH, DEFAULT_NODE_HEIGHT])[1] for nid in positions
    )

    fx = _snap(min_x - padding_x, snap_grid)
    fy = _snap(min_y - padding_top, snap_grid)
    fw = _snap((max_x - min_x) + 2.0 * padding_x, snap_grid)
    fh = _snap((max_y - min_y) + padding_top + padding_bottom, snap_grid)
    return ([fx, fy], [max(256.0, fw), max(192.0, fh)])
