"""Shared isolated evaluation for overview and quick sheets, negotiated per snapshot."""

from __future__ import annotations

from pathlib import Path

from ..protocol import BridgeRPCError
from . import lookdev
from .contact_sheet import load_preview_pil_and_cleanup
from .evidence import check_snapshot


def view_options(name: str, presets: dict, lighting: str) -> dict:
    options = {"preset": name, **presets[name]}
    if lighting != "physical_sky":
        for key in ("sun_xy", "sun_intensity", "sky_intensity"):
            options.pop(key, None)
    return options


def request_review_batch(
    client,
    state: Path,
    report: dict,
    names,
    presets: dict,
    maps: set[str],
    tile_size: int,
    factor: int,
    exposure: float,
    rotation: float,
    samples: int,
    cache: bool,
    check_light,
):
    """Drain every file even if one pass or the snapshot is invalid."""
    size = tile_size * factor
    cap = report["capabilities"]["batch_render"]
    native = [name for name in names if name in presets and name != "cube"]
    if size > cap["max_size"] or not 2 <= len(native) <= cap["max_views"]:
        return {}, None
    lighting = report["lighting"]
    iid = report["instance_id"]
    params = {
        "graph_id": report["graph_id"],
        "expected_revision": report["revision"],
        "size": size,
        "views": [view_options(name, presets, lighting) for name in native],
        "exposure": exposure,
        "environment_rotation": rotation,
        "displacement": report["displacement"],
        "lighting": lighting,
        "diffuse_samples": samples,
        "controls": report["controls"],
        "cache": cache,
        "maps": sorted(maps),
        "timeout_ms": 300000,
    }
    result = client.call(
        "preview.render_material_batch", params, instance_id=iid, timeout_sec=305
    )
    prepared = []
    images_by_path = {}
    display = {}
    failure = None
    for info in result.get("views", []):
        try:
            images = lookdev.consume(info, state, iid, ["output", "uv"], size)
            check_snapshot(report, info)
            if info.get("controls") != report["controls"]:
                raise ValueError("Unconfirmed batch controls")
            check_light(info, lighting)
            lookdev.verify_samples(info, samples)
            lookdev.resolve_samples(images, tile_size, factor)
            prepared.append((info, images["output"], images["uv"]))
        except (BridgeRPCError, OSError, ValueError) as exc:
            failure = exc
    for name, path in result.get("map_paths", {}).items():
        try:
            if path not in images_by_path:
                images_by_path[path] = load_preview_pil_and_cleanup(
                    state_dir=state, instance_id=iid, relative_path=path
                )
            display[name] = images_by_path[path]
        except (BridgeRPCError, OSError, ValueError) as exc:
            failure = exc
    check_snapshot(report, result)
    if failure:
        raise failure
    expected_maps = {
        r["channel"]
        for r in report["channels"]
        if r["source"] and r["pin"] and r["channel"] in maps
    }
    if [
        v.get("preset") for v, _, _ in prepared
    ] != native or display.keys() != expected_maps:
        raise ValueError("Incomplete batch response")
    return dict(zip(native, prepared)), display
