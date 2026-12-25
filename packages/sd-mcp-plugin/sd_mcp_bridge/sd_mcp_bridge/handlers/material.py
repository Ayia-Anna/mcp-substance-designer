"""Native PBR Render evaluation in a private package, independent of the editor's 3D view."""

from contextlib import ExitStack
import secrets
import shutil
import tempfile
from pathlib import Path

from ..instances import _restrict_dir_permissions, _restrict_file_permissions
from ..protocol import BridgeRPCError, ErrorCode
from ..revisions import compute_graph_revision
from ..sd_env import check_compute_budget
from ..sd_value_codec import normalize_inheritance_mode
from ..sdk_errors import SDK_ERRORS
from ..texture_io import (
    _extract_sd_texture,
    _find_output_property,
    _save_texture,
    cleanup_expired_previews,
    get_preview_tmp_root,
    isolated_graph,
)
from .nodes import _invalid, _resolve_library_resource

SKY_URI = "library://builtin/panorama_physical_sun_sky.sbs#panorama_physical_sun_sky"
RENDER_URI = "library://builtin/pbr_render2.sbs#PBR_render"
CHANNELS = {
    "basecolor",
    "metallic",
    "roughness",
    "normal",
    "height",
    "opacity",
    "ambient_occlusion",
    "emissive",
    "environment_map",
}


def number(name, value, lo, hi):
    if type(value) not in (int, float) or not lo <= value <= hi:
        raise _invalid(f"{name} must be within [{lo}, {hi}]")
    return float(value)


def sky_settings(params):
    xy = params.get("sun_xy", [0.5, 0.25])
    if not isinstance(xy, list) or len(xy) != 2:
        raise _invalid("Expected two normalized sun coordinates.")
    return {
        "sun_pos": [number("sun_xy", v, 0, 1) for v in xy],
        "sun_intensity": number("sun_intensity", params.get("sun_intensity", 1), 0, 1),
        "sky_intensity": number("sky_intensity", params.get("sky_intensity", 1), 0, 1),
    }


def settings(params):
    mesh = params.get("mesh", "plane")
    shapes = ("sphere", "plane", "cylinder")
    xy = params.get("camera_xy", [0.5, 0.5])
    if mesh not in shapes or not isinstance(xy, list) or len(xy) != 2:
        raise _invalid("Expected plane, sphere or cylinder and a two-component camera_xy.")
    return {
        "shape": shapes.index(mesh),
        "camera_dir_xy": [number("camera_xy", v, 0, 1) for v in xy],
        "camera_distance": number("distance", params.get("distance", 2), 0.1, 4),
        "camera_fov": number("fov", params.get("fov", 30), 0.01, 100),
        "camera_exposure": number("exposure", params.get("exposure", 0), -4, 4),
        # The misspelling is part of Adobe's published graph identifier.
        "envrionment_rotation_horizontal": number(
            "environment_rotation", params.get("environment_rotation", 0), -360, 360
        )
        % 360
        / 360,
        "uv_tiling": number("tiling", params.get("tiling", 1), 1, 6),
        "displacement_intensity": number("displacement", params.get("displacement", 0.1), 0, 0.5),
    }


def sources(snapshots, edges):
    identifiers = {}
    for nid, definition, *_, annotations in snapshots:
        if definition != "sbs::compositing::output":
            continue
        names = [u.get("name") for u in annotations.get("usages") or [] if isinstance(u, dict)]
        for name in names + [annotations.get("identifier")]:
            key = str(name).lower().replace("_", "")
            channel = {
                "ao": "ambient_occlusion",
                "ambientocclusion": "ambient_occlusion",
                "environmentmap": "environment_map",
            }.get(key, key)
            if channel in CHANNELS:
                identifiers[nid] = channel
                break
    links = {}
    for src, pin, dst, target in edges:
        channel = identifiers.get(dst)
        if channel and target == "inputNodeOutput":
            if channel in links:
                raise _invalid(f"Multiple connected outputs for {channel}.")
            links[channel] = (src, pin)
    if not links.keys() - {"environment_map"}:
        raise _invalid("Connect at least one recognized PBR output first.")
    return links


def set_shape(node, prop, value, codec):
    """Instance dropdowns can be local enums missing from SDValueEnum's global registry."""
    def matches():
        current = node.getPropertyValue(prop)
        return current is not None and current.get() == value

    if matches():
        return

    def local_enum():
        for member in prop.getType().getEnumerators():
            candidate = member.getDefaultValue()
            if candidate is not None and candidate.get() == value:
                return candidate
        return None

    def integer():
        from sd.api.sdvalueint import SDValueInt

        return SDValueInt.sNew(value)

    failures = []
    for make in (local_enum, integer, lambda: codec.json_to_sd_value(prop, value)):
        try:
            candidate = make()
            if candidate is not None:
                node.setInputPropertyValueFromId("shape", candidate)
                if matches():
                    return
        except SDK_ERRORS as exc:
            failures.append(str(exc))
    raise ValueError(f"Could not verify PBR shape {value}: {failures}")


def create_node(handler, target, resource, values, size):
    env = handler.env
    category = env.get_property_category()
    node = target.newInstanceNode(resource)
    for key, value in values.items():
        prop = node.getPropertyFromId(key, category.Input)
        if prop is None:
            raise ValueError(f"PBR Render input {key} unavailable")
        if key == "shape":
            set_shape(node, prop, value, handler.codec)
        else:
            node.setInputPropertyValueFromId(key, handler.codec.json_to_sd_value(prop, value))
    output_size = node.getPropertyFromId("$outputsize", category.Input)
    node.setInputPropertyInheritanceMethodFromId("$outputsize", normalize_inheritance_mode(env, "absolute"))
    node.setInputPropertyValueFromId(
        "$outputsize", handler.codec.json_to_sd_value(output_size, [size.bit_length() - 1] * 2)
    )
    return node


def evaluate(handler, target, links, values, sky, size, path, resources):
    category = handler.env.get_property_category()
    node = create_node(handler, target, resources[RENDER_URI], values, size)
    if sky:
        light = create_node(handler, target, resources[SKY_URI], sky, size)
        if light.newPropertyConnectionFromId("output", node, "environment_map") is None:
            raise ValueError("Could not bind physical sky")
    for channel, (src, pin) in links.items():
        upstream = target.getNodeFromId(src)
        if upstream is None or upstream.newPropertyConnectionFromId(pin, node, channel) is None:
            raise ValueError(f"Could not bind {channel}")
    probe = target.newNode("sbs::compositing::output")
    if node.newPropertyConnectionFromId("output", probe, "inputNodeOutput") is None:
        raise ValueError("Could not bind render output")
    target.compute()
    tex = _extract_sd_texture(node, _find_output_property(node, "output", category))
    if tex is None:
        raise ValueError("Empty PBR Render output")
    dimensions, _ = _save_texture(tex, path)
    if dimensions != [size, size]:
        raise ValueError(f"Unexpected native render size {dimensions}")


def render(handler, params):
    values = settings(params)
    size = params.get("size", 512)
    if type(size) is not int or size not in (256, 512, 1024) or not params.get("graph_id"):
        raise _invalid("Specify graph_id and size 256, 512 or 1024.")
    gid, graph = handler.handles.resolve_graph(params["graph_id"], user_only=True)
    iid = handler.instance_id
    edges, snapshots = [], []
    rev = compute_graph_revision(
        iid, gid, graph, handler.env, handler.codec, edges_out=edges, summary_nodes=snapshots
    )
    links = sources(snapshots, edges)
    sky = None if "environment_map" in links else sky_settings(params)
    check_compute_budget(graph, 2048, handler.env, handler.codec)
    cleanup_expired_previews(iid, state_dir=handler.state_dir)
    directory = get_preview_tmp_root(iid, state_dir=handler.state_dir) / ("prev_" + secrets.token_hex(8))
    directory.mkdir(mode=0o700)
    path = directory / "preview.png"
    try:
        _restrict_dir_permissions(directory)
        with tempfile.TemporaryDirectory(dir=directory) as tmp, ExitStack() as cleanup:
            resources = {
                uri: _resolve_library_resource(handler.env, uri, cleanup=cleanup)
                for uri in ([RENDER_URI, SKY_URI] if sky else [RENDER_URI])
            }
            with isolated_graph(handler.env, graph, Path(tmp)) as target:
                evaluate(handler, target, links, values, sky, size, path, resources)
        _restrict_file_permissions(path)
    except SDK_ERRORS as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", f"Isolated PBR render failed: {exc}"
        ) from exc
    return {
        "instance_id": iid,
        "graph_id": gid,
        "revision": rev,
        "channels": sorted(links),
        "environment": "physical_sky" if sky else "graph",
        "relative_path": f"{directory.name}/preview.png",
        "evaluation_mode": "isolated_pbr_render",
        "mesh": params.get("mesh", "plane"),
        "original_size": [size, size],
    }
