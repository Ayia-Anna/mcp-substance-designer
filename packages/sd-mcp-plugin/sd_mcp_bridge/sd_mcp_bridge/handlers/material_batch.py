"""Render bounded groups of views using one private graph and one dependency walk."""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from ..instances import _restrict_dir_permissions, _restrict_file_permissions
from ..protocol import BridgeRPCError, ErrorCode
from ..revisions import compute_graph_revision
from ..sd_env import check_compute_budget
from ..sdk_errors import SDK_ERRORS
from ..texture_io import cleanup_expired_previews, get_preview_tmp_root, isolated_graph
from . import material as pbr
from .nodes import _invalid

_MAPS = {"basecolor", "normal", "roughness", "metallic", "height", "ambientocclusion"}


@dataclass
class _View:
    settings: dict
    light_uri: str | None
    light: dict | None
    environment: str
    mesh: str
    paths: dict[str, Path] = field(default_factory=dict)
    key: bytes | None = None
    hit: bool = False


def _stage(root: Path, created: list[Path]) -> Path:
    directory = root / ("prev_" + secrets.token_hex(8))
    directory.mkdir(mode=0o700)
    created.append(directory)
    _restrict_dir_permissions(directory)
    return directory / "preview.png"


def _paths(paths):
    return {name: f"{path.parent.name}/preview.png" for name, path in paths.items()}


def _fingerprint(handler, target, tmp, resources, sources, snapshot):
    try:
        key = pbr.procedural_key(
            tmp / "probe.sbs",
            handler.env.get_default_resources_dir() / "packages",
            resources,
            sources,
            snapshot,
        )
    except SDK_ERRORS:
        key = None
    if key is not None:
        return key, "procedural_dependencies"
    key = pbr.cache_key(handler, target, sources, snapshot)
    return key, "input_pixels" if key is not None else "bypass"


def _restore_files(key, paths):
    if key not in pbr._CACHE or not paths.keys() <= pbr._CACHE[key].keys():
        return False
    for name, path in paths.items():
        path.write_bytes(pbr._CACHE[key][name])
    pbr._CACHE.move_to_end(key)
    return True


def _restore(view, fingerprint, links, size):
    if fingerprint is None:
        return
    values = [view.settings, view.light_uri, view.light, links, size]
    view.key = hashlib.sha256(
        fingerprint + json.dumps(values, sort_keys=True).encode()
    ).digest()
    view.hit = _restore_files(view.key, view.paths)


def _compute(handler, target, links, size, resources, views, maps, inputs_ready):
    pending = [view for view in views if not view.hit]
    if not pending and not maps:
        return
    if len(pending) == 1 and not maps:
        view = pending[0]
        pbr.evaluate(
            handler,
            target,
            links,
            view.settings,
            view.light_uri,
            view.light,
            size,
            view.paths,
            resources,
        )
        return
    nodes = [
        pbr.bind_render(
            handler,
            target,
            links,
            v.settings,
            v.light_uri,
            v.light,
            size,
            v.paths,
            resources,
        )
        for v in pending
    ]
    if pending or not inputs_ready:
        target.compute()
    for view, node in zip(pending, nodes):
        pbr.save_passes(handler, node, size, view.paths)
    # Original connected outputs remain on the clone even for inputs disabled by controls.
    category = handler.env.get_property_category()
    for (src, pin), path in maps.items():
        source = target.getNodeFromId(src)
        texture = pbr._extract_sd_texture(
            source, pbr._find_output_property(source, pin, category)
        )
        if texture is None:
            raise ValueError("No display texture at connected output")
        pbr._save_texture(texture, path)


def _render_group(handler, params, requests, passes, channels):
    gid, graph = handler.handles.resolve_graph(params["graph_id"], user_only=True)
    iid = handler.instance_id
    edges, snapshots = [], []
    rev = compute_graph_revision(
        iid,
        gid,
        graph,
        handler.env,
        handler.codec,
        edges_out=edges,
        summary_nodes=snapshots,
    )
    if params.get("expected_revision", rev) != rev:
        raise BridgeRPCError(
            ErrorCode.STALE_TARGET, "STALE_TARGET", "Graph changed before rendering."
        )
    snapshot = {"instance_id": iid, "graph_id": gid, "revision": rev}
    sources = pbr.sources(snapshots, edges)
    controls = params.get("controls", {})
    size = params.get("size", 512)
    views = []
    # Controls and lighting mode are shared. Only camera and studio shape vary.
    for request in requests:
        values = pbr.settings(request)
        links = sources.copy()
        pbr.apply_controls(controls, links, values)
        mode, uri, lighting = pbr.lighting_setup(request, links, values)
        views.append(_View(values, uri, lighting, mode, request.get("mesh", "plane")))
    if len({v.environment for v in views}) != 1:
        raise _invalid("All views must share an environment type.")
    check_compute_budget(graph, 2048, handler.env, handler.codec)
    cleanup_expired_previews(iid, state_dir=handler.state_dir)
    root = get_preview_tmp_root(iid, state_dir=handler.state_dir)
    created = []
    strategy = "bypass"
    maps, map_paths = {}, {}
    map_key, map_hit = None, False
    try:
        for view in views:
            view.paths = {name: _stage(root, created) for name in passes}
        for channel in channels:
            source = sources.get(pbr.PINS[channel])
            if source:
                if source not in maps:
                    maps[source] = _stage(root, created)
                map_paths[channel] = maps[source]
        with tempfile.TemporaryDirectory(dir=created[0]) as tmp, ExitStack() as cleanup:
            resources = pbr.resolve_resources(handler, views[0].light_uri, cleanup)
            with isolated_graph(handler.env, graph, Path(tmp)) as target:
                if params.get("cache") is True:
                    fingerprint, strategy = _fingerprint(
                        handler, target, Path(tmp), resources, sources, snapshot
                    )
                    for view in views:
                        _restore(view, fingerprint, links, size)
                    if maps and fingerprint is not None:
                        # These keys are (source node, pin) pairs, independent of camera.
                        map_key = hashlib.sha256(b"display" + fingerprint).digest()
                        map_hit = _restore_files(map_key, maps)
                _compute(
                    handler,
                    target,
                    links,
                    size,
                    resources,
                    views,
                    {} if map_hit else maps,
                    inputs_ready=strategy == "input_pixels",
                )
        for directory in created:
            _restrict_file_permissions(directory / "preview.png")
        for view in views:
            if view.key and not view.hit:
                pbr.remember(view.key, view.paths)
        # Bound the display maps within the existing preview cache budget.
        if (
            map_key
            and not map_hit
            and sum(p.stat().st_size for p in maps.values()) <= 8 << 20
        ):
            pbr.remember(map_key, maps)
    except SDK_ERRORS as exc:
        for directory in created:
            shutil.rmtree(directory, ignore_errors=True)
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Isolated PBR render failed: {exc}",
        ) from exc
    results = [
        {
            **snapshot,
            "channels": sorted(links),
            "environment": view.environment,
            "settings": view.settings,
            "diffuse_samples": 1 << view.settings["diffuse_quality"],
            "controls": controls,
            "light_settings": view.light,
            "cache_validation": strategy,
            "cache": "hit" if view.hit else "miss" if view.key else "bypass",
            "pass_paths": _paths(view.paths),
            "evaluation_mode": "isolated_pbr_render",
            "mesh": view.mesh,
            "original_size": [size, size],
        }
        for view in views
    ]
    return {**snapshot, "views": results, "map_paths": _paths(map_paths)}


def render_one(handler, params):
    size = params.get("size", 512)
    passes = params.get("passes", ["output"])
    if (
        type(size) is not int
        or size not in (256, 512, 1024, 2048, 4096)
        or (size == 4096 and passes != ["output"])
        or not params.get("graph_id")
    ):
        raise _invalid(
            "Specify graph_id and side 256/512/1024/2048 or 4096 for beauty only."
        )
    if (
        not isinstance(passes, list)
        or not passes
        or any(p not in pbr.PASSES for p in passes)
        or len(set(passes)) != len(passes)
    ):
        raise _invalid("Expected distinct native PBR passes.")
    result = _render_group(handler, params, [params], passes, [])["views"][0]
    if "passes" not in params:
        result["relative_path"] = result.pop("pass_paths")["output"]
    return result


def render_batch(handler, params):
    """One snapshot for overview/quick. Keep large renders sequential to bound VRAM."""
    size = params.get("size")
    views = params.get("views")
    maps = params.get("maps", [])
    if (
        not params.get("graph_id")
        or not params.get("expected_revision")
        or type(size) is not int
        or size not in (256, 512, 1024)
        or size > pbr.BATCH_MAX_SIZE
        or not isinstance(views, list)
        or not 2 <= len(views) <= pbr.BATCH_MAX_VIEWS
        or not isinstance(maps, list)
        or len(maps) > len(_MAPS)
        or any(not isinstance(v, str) or v not in _MAPS for v in maps)
    ):
        raise _invalid("Invalid batch revision, size, views or map channels.")
    allowed = {
        "preset",
        "mesh",
        "camera_xy",
        "distance",
        "fov",
        "tiling",
        "sun_xy",
        "sun_intensity",
        "sky_intensity",
    }
    if any(
        not isinstance(view, dict)
        or view.keys() - allowed
        or not isinstance(view.get("preset"), str)
        for view in views
    ):
        raise _invalid("Expected per-view camera and lighting presets only.")
    requests = [{**params, **view} for view in views]
    result = _render_group(handler, params, requests, ["output", "uv"], maps)
    for view, request in zip(result["views"], views):
        view["preset"] = request["preset"]
    return result
