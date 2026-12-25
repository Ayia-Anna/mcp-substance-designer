"""Native PBR Render evaluation in a private package, independent of the editor's 3D view."""

from contextlib import ExitStack
import secrets
import hashlib
import xml.etree.ElementTree as ET
import json
from collections import OrderedDict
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
    copy_texture_pixels_to_npy_bytes,
    get_preview_tmp_root,
    isolated_graph,
)
from .nodes import _invalid, _resolve_library_resource

STUDIO_URI = "library://builtin/panorama_shape.sbs#panorama_shape"
SKY_URI = "library://builtin/panorama_physical_sun_sky.sbs#panorama_physical_sun_sky"
RENDER_URI = "library://builtin/pbr_render2.sbs#PBR_render"
PASSES = ("output", "raw_irradiance", "raw_specular", "normalws", "normal", "uv")
PINS = {
    key.lower().replace("_", ""): key
    for key in (
        "basecolor",
        "metallic",
        "roughness",
        "normal",
        "height",
        "opacity",
        "ambient_occlusion",
        "emissive",
        "environment_map",
        "anisotropyLevel",
        "anisotropyAngle",
        "specularlevel",
        "translucency",
        "scatteringdistancescale",
    )
}
ALIASES = {
    "ao": "ambientocclusion",
    "metalness": "metallic",
    "albedo": "basecolor",
    "anisotropy": "anisotropylevel",
    "anisotropyrotation": "anisotropyangle",
}
FLAGS = (
    "enable_sss",
    "enable_clearcoat",
    "inherit_normal_from_base_layer",
    "use_anisotropy",
    "use_normal",
)
ENUMS = ("dielectric_f0_input", "normal_format", "opacity_mode")
LIMITS = {
    "ambient_occlusion_intensity": [0, 1],
    "dielectric_f0": [0, 0.08],
    "clearcoat_weight": [0, 1],
    "coat_specular_level": [0, 1],
    "sss_redshift": [0, 1],
    "sss_rayleigh": [0, 1],
    "scattering_distance": [0, 1],
}


def inventory(outputs, connections):
    edges = {
        e["to_node"]: [e["from_node"], e["from_pin"]]
        for e in connections
        if e["to_pin"] == "inputNodeOutput"
    }
    rows = []
    for output in outputs:
        oid = output["node_id"]
        usages = [
            u
            for u in output.get("usages") or []
            if isinstance(u, dict) and u.get("name")
        ]
        for u in usages or [{}]:
            name = u.get("name") or output.get("identifier") or oid
            key = "".join(c for c in str(name).lower() if c.isalnum())
            key = ALIASES.get(key, key)
            components = str(u.get("components") or "RGBA").upper()
            reason = None
            if key not in PINS:
                reason = "no native input"
            elif len(usages) > 1 or components not in ("RGBA", "RGB", "L"):
                reason = "component extraction required"
            rows.append(
                dict(
                    node_id=oid,
                    identifier=output.get("identifier"),
                    usage=name,
                    channel=key,
                    components=components,
                    color_space=u.get("color_space"),
                    source=edges.get(oid),
                    pin=None if reason else PINS[key],
                    reason=reason,
                )
            )
    return dict(
        outputs=rows,
        pins=PINS,
        passes=PASSES,
        flags=FLAGS,
        binary_enums=ENUMS,
        limits=LIMITS,
    )


def apply_controls(controls, links, values):
    if not isinstance(controls, dict):
        raise _invalid("Expected controls object.")
    for key, value in controls.items():
        if key in FLAGS and type(value) is bool:
            if key == "use_anisotropy":
                if not value:
                    links.pop("anisotropyLevel", None)
                    links.pop("anisotropyAngle", None)
                elif "anisotropyLevel" not in links:
                    raise _invalid("Missing anisotropyLevel.")
                continue
            if key == "use_normal":
                if not value:
                    links.pop("normal", None)
                elif "normal" not in links:
                    raise _invalid("Missing normal.")
                continue
            values[key] = value
        elif key in LIMITS:
            values[key] = number(key, value, *LIMITS[key])
        elif key in ENUMS and type(value) is int and value in (0, 1):
            values[key] = value
        else:
            raise _invalid(f"Unsupported control or value: {key}")
    for active, pin in [
        (values.get("enable_sss"), "translucency"),
        (values.get("dielectric_f0_input"), "specularlevel"),
        (values.get("ambient_occlusion_intensity"), "ambient_occlusion"),
    ]:
        if active and pin not in links:
            raise _invalid(f"Missing required input: {pin}")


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


def studio_settings(preset):
    """White rectangular softbox plus neutral fill in a lat-long panorama."""
    # Offset is in Panorama Shape's transformed coordinates (four units per turn).
    offset, key, fill = {
        "grazing": ([0.0, 0.08], 4.0, 0.24),
        "soft": ([0.28, 0.22], 0.0, 0.84),
        "rim": ([2.25, 0.12], 5.0, 0.16),
    }.get(preset, ([0.28, 0.22], 3.0, 0.32))
    return dict(
        offset=offset,
        shape_color=[1.0] * 3,
        shape_intensity=key,
        shape_soft_borders=0.35,
        hotspot_intensity=0.0,
        enable_background=True,
        background_color=[fill, fill, fill, 1.0],
    )


def lighting_setup(params, links, values):
    mode = params.get("lighting", "auto")
    if mode not in ("auto", "studio", "graph", "physical_sky"):
        raise _invalid("Unknown lighting mode.")
    if mode == "auto":
        if "environment_map" in links:
            mode = "graph"
        elif any(k in params for k in ("sun_xy", "sun_intensity", "sky_intensity")):
            mode = "physical_sky"
        else:
            mode = "studio"
    if mode == "graph":
        if "environment_map" not in links:
            raise _invalid("Graph lighting requires a connected environment_map.")
        return mode, None, None
    # links belongs to this isolated evaluation, never to the source graph.
    links.pop("environment_map", None)
    if mode == "physical_sky":
        return mode, SKY_URI, sky_settings(params)
    values.update(
        background_mode=0,
        background_color=[0.18, 0.18, 0.18, 1.0],
        enable_post_effects=False,
    )
    return mode, STUDIO_URI, studio_settings(params.get("preset"))


def settings(params):
    samples = params.get("diffuse_samples", 128)
    if type(samples) is not int or samples not in (16, 32, 64, 128):
        raise _invalid("Expected 16, 32, 64 or 128 diffuse samples.")
    mesh = params.get("mesh", "plane")
    shapes = ("sphere", "plane", "cylinder")
    xy = params.get("camera_xy", [0.5, 0.5])
    if mesh not in shapes or not isinstance(xy, list) or len(xy) != 2:
        raise _invalid(
            "Expected plane, sphere or cylinder and a two-component camera_xy."
        )
    return {
        "shape": shapes.index(mesh),
        "diffuse_quality": samples.bit_length() - 1,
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
        "displacement_intensity": number(
            "displacement", params.get("displacement", 0.001), 0, 0.5
        ),
    }


def sources(snapshots, edges):
    outputs = [
        dict(ann, node_id=nid)
        for nid, definition, *_, ann in snapshots
        if definition == "sbs::compositing::output"
    ]
    targets = [c for _, _, c, d in edges if d == "inputNodeOutput"]
    if len(targets) != len(set(targets)):
        raise _invalid("Multiple input connections for output.")
    connections = [
        dict(from_node=a, from_pin=b, to_node=c, to_pin=d) for a, b, c, d in edges
    ]
    links = {}
    for row in inventory(outputs, connections)["outputs"]:
        channel = row["pin"]
        if channel and row["source"]:
            if channel in links:
                raise _invalid(f"Multiple connected outputs for {channel}.")
            links[channel] = tuple(row["source"])
    if not links.keys() - {"environment_map"}:
        raise _invalid("Connect at least one recognized PBR output first.")
    return links


def set_shape(node, prop, value, codec, key="shape"):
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
                node.setInputPropertyValueFromId(key, candidate)
                if matches():
                    return
        except SDK_ERRORS as exc:
            failures.append(str(exc))
    raise ValueError(f"Could not verify PBR {key} {value}: {failures}")


def create_node(handler, target, resource, values, size):
    env = handler.env
    category = env.get_property_category()
    node = target.newInstanceNode(resource)
    for key, value in values.items():
        prop = node.getPropertyFromId(key, category.Input)
        if prop is None:
            raise ValueError(f"PBR Render input {key} unavailable")
        if key in ("shape", "background_mode", "diffuse_quality", *ENUMS):
            set_shape(node, prop, value, handler.codec, key)
        else:
            node.setInputPropertyValueFromId(
                key, handler.codec.json_to_sd_value(prop, value)
            )
            if key in LIMITS or key in FLAGS:
                actual = node.getPropertyValue(prop)
                if actual is None or abs(actual.get() - value) > 1e-5:
                    raise ValueError(f"Unconfirmed PBR control {key}")
    output_size = node.getPropertyFromId("$outputsize", category.Input)
    node.setInputPropertyInheritanceMethodFromId(
        "$outputsize", normalize_inheritance_mode(env, "absolute")
    )
    node.setInputPropertyValueFromId(
        "$outputsize",
        handler.codec.json_to_sd_value(output_size, [size.bit_length() - 1] * 2),
    )
    return node


def evaluate(
    handler, target, links, values, light_uri, lighting, size, path, resources
):
    category = handler.env.get_property_category()
    node = create_node(handler, target, resources[RENDER_URI], values, size)
    if light_uri:
        light = create_node(handler, target, resources[light_uri], lighting, size)
        if light.newPropertyConnectionFromId("output", node, "environment_map") is None:
            raise ValueError("Could not bind render environment")
    for channel, (src, pin) in links.items():
        upstream = target.getNodeFromId(src)
        if (
            upstream is None
            or upstream.newPropertyConnectionFromId(pin, node, channel) is None
        ):
            raise ValueError(f"Could not bind {channel}")
    for output in path:
        probe = target.newNode("sbs::compositing::output")
        if node.newPropertyConnectionFromId(output, probe, "inputNodeOutput") is None:
            raise ValueError(f"Could not bind render output {output}")
    target.compute()
    for output, destination in path.items():
        tex = _extract_sd_texture(node, _find_output_property(node, output, category))
        if tex is None:
            raise ValueError(f"Empty PBR Render output {output}")
        dimensions, _ = _save_texture(tex, destination)
        if dimensions != [size, size]:
            raise ValueError(f"Unexpected native render size {dimensions}")


# Designer dispatches render calls on the main thread.
_CACHE = OrderedDict()


def procedural_key(snapshot, packages, resources, links, settings):
    """Fingerprint the private, in-memory package snapshot and its builtin closure.
    Never follow user-provided filenames outside the Designer package library.
    """
    packages = packages.resolve()
    digest = hashlib.sha256(json.dumps([settings, links], sort_keys=True).encode())
    pending = [
        uri.split("#")[0].removeprefix("library://builtin/") for uri in resources
    ]
    seen = set()
    remaining = 64 << 20
    path = snapshot
    while True:
        remaining -= path.stat().st_size
        if remaining < 0:
            return None
        data = path.read_bytes()
        root = ET.fromstring(data)
        if root.find("content") is None or any(
            child.tag not in ("graph", "group", "function", "resource")
            for child in root.findall(".//content/*")
        ):
            return None
        if path == snapshot:
            # The temporary package may be assigned a fresh file UID.
            for tag in ("dependencies", "content"):
                section = root.find(tag)
                if section is not None:
                    digest.update(ET.tostring(section))
        else:
            digest.update(hashlib.sha256(data).digest())
        for asset in root.iter("resource"):
            ref = asset.find("filepath")
            uri = ref.get("v", "") if ref is not None else ""
            if (
                path == snapshot
                or not uri.startswith("sbs://resources/")
                or ":" in uri[6:]
            ):
                return None
            bitmap = (packages / uri[6:]).resolve()
            bitmap.relative_to(packages)
            remaining -= bitmap.stat().st_size
            if remaining < 0:
                return None
            digest.update(hashlib.sha256(bitmap.read_bytes()).digest())
        for entry in root.iter("filename"):
            name = entry.get("v", "")
            if name == "?himself":
                continue
            if not name.startswith("sbs://"):
                return None
            pending.append(name[6:])
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if (
                len(seen) > 256
                or not name.lower().endswith(".sbs")
                or any(c in name for c in (":", "\\", "/"))
            ):
                return None
            path = (packages / name).resolve()
            path.relative_to(packages)
            digest.update(name.encode())
            break
        else:
            return digest.digest()


def cache_key(handler, target, links, *settings):
    try:
        target.compute()
        category = handler.env.get_property_category()
        digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode())
        for channel, (src, pin) in sorted(links.items()):
            node = target.getNodeFromId(src)
            tex = _extract_sd_texture(node, _find_output_property(node, pin, category))
            pixels, meta = copy_texture_pixels_to_npy_bytes(tex)
            digest.update(json.dumps([channel, meta], sort_keys=True).encode())
            digest.update(pixels)
            del pixels
        return digest.digest()
    except SDK_ERRORS:
        return None


def remember(key, paths):
    data = _CACHE.pop(key, {})
    data.update({name: path.read_bytes() for name, path in paths.items()})
    _CACHE[key] = data
    while (
        len(_CACHE) > 32
        or sum(len(b) for item in _CACHE.values() for b in item.values()) > 48 << 20
    ):
        _CACHE.popitem(last=False)


def render(handler, params):
    values = settings(params)
    size = params.get("size", 512)
    if (
        type(size) is not int
        or size not in (256, 512, 1024, 2048, 4096)
        or (size == 4096 and params.get("passes", ["output"]) != ["output"])
        or not params.get("graph_id")
    ):
        raise _invalid(
            "Specify graph_id and side 256/512/1024/2048 or 4096 for beauty only."
        )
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
    links = sources(snapshots, edges)
    controls = params.get("controls", {})
    apply_controls(controls, links, values)
    passes = params.get("passes", ["output"])
    if (
        not isinstance(passes, list)
        or not passes
        or any(p not in PASSES for p in passes)
        or len(set(passes)) != len(passes)
    ):
        raise _invalid("Expected distinct native PBR passes.")
    mode, light_uri, lighting = lighting_setup(params, links, values)
    check_compute_budget(graph, 2048, handler.env, handler.codec)
    cleanup_expired_previews(iid, state_dir=handler.state_dir)
    root = get_preview_tmp_root(iid, state_dir=handler.state_dir)
    paths = {}
    hit = False
    key = None
    strategy = "bypass"
    try:
        for output in passes:
            directory = root / ("prev_" + secrets.token_hex(8))
            directory.mkdir(mode=0o700)
            paths[output] = directory / "preview.png"
            _restrict_dir_permissions(directory)
        with tempfile.TemporaryDirectory(dir=directory) as tmp, ExitStack() as cleanup:
            resources = {
                uri: _resolve_library_resource(handler.env, uri, cleanup=cleanup)
                for uri in ([RENDER_URI, light_uri] if light_uri else [RENDER_URI])
            }
            with isolated_graph(handler.env, graph, Path(tmp)) as target:
                if params.get("cache") is True:
                    identity = (iid, gid, rev, values, light_uri, lighting, size)
                    try:
                        key = procedural_key(
                            Path(tmp) / "probe.sbs",
                            handler.env.get_default_resources_dir() / "packages",
                            resources,
                            links,
                            identity,
                        )
                    except SDK_ERRORS:
                        key = None
                    if key is not None:
                        strategy = "procedural_dependencies"
                    else:
                        key = cache_key(handler, target, links, *identity)
                        if key is not None:
                            strategy = "input_pixels"
                if key in _CACHE and paths.keys() <= _CACHE[key].keys():
                    for name, path in paths.items():
                        path.write_bytes(_CACHE[key][name])
                    _CACHE.move_to_end(key)
                    hit = True
                else:
                    evaluate(
                        handler,
                        target,
                        links,
                        values,
                        light_uri,
                        lighting,
                        size,
                        paths,
                        resources,
                    )
        for path in paths.values():
            _restrict_file_permissions(path)
        if key and not hit:
            remember(key, paths)
    except SDK_ERRORS as exc:
        for path in paths.values():
            shutil.rmtree(path.parent, ignore_errors=True)
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Isolated PBR render failed: {exc}",
        ) from exc
    return {
        "instance_id": iid,
        "graph_id": gid,
        "revision": rev,
        "channels": sorted(links),
        "environment": mode,
        "settings": values,
        "diffuse_samples": 1 << values["diffuse_quality"],
        "controls": controls,
        "light_settings": lighting,
        "cache_validation": strategy,
        "cache": "hit" if hit else "miss" if key else "bypass",
        **(
            {
                "pass_paths": {
                    k: f"{v.parent.name}/preview.png" for k, v in paths.items()
                }
            }
            if "passes" in params
            else {"relative_path": f"{directory.name}/preview.png"}
        ),
        "evaluation_mode": "isolated_pbr_render",
        "mesh": params.get("mesh", "plane"),
        "original_size": [size, size],
    }
