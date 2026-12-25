"""Software box preview using the graph's display maps, independent of Designer UI."""

import math
import numpy as np
from PIL import Image
from ..protocol import BridgeRPCError, ErrorCode
from .contact_sheet import load_preview_pil_and_cleanup


def _unit(v):
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-7)


def shade_cube(maps, size, exposure, rotation, supersampling=4):
    """Shade one ray per subpixel, limiting temporary ray buffers to a strip."""
    if type(supersampling) is not int or supersampling not in (1, 2, 4):
        raise ValueError("Expected 1, 2 or 4 samples per axis.")
    side = size * supersampling
    textures = {
        k: np.asarray(im.convert("RGB"))
        for k, im in maps.items()
        if k in {"basecolor", "normal", "roughness", "metallic", "ambientocclusion"}
    }
    axis = ((np.arange(side, dtype=np.float32) + 0.5) / side - 0.5) * 0.39
    canvas = np.empty((side, side, 3), dtype=np.uint8)
    rows = max(1, 131072 // side)
    for y in range(0, side, rows):
        canvas[y : y + rows] = _shade_strip(
            textures, axis, axis[y : y + rows], exposure, rotation
        )
    image = Image.fromarray(canvas)
    if supersampling > 1:
        image = image.resize((size, size), Image.Resampling.BOX)
    return image.convert("RGBA")


def _shade_strip(maps, axis, vertical, exposure, rotation):
    # Intersect perspective rays with a box, then refine at rounded edges.
    eye = np.array([5.4, 2.35, 6.3], dtype=np.float32)
    forward = _unit(-eye)
    right = _unit(np.cross(forward, [0.0, 1.0, 0.0])).astype(np.float32)
    up = np.cross(right, forward)
    ray = _unit(forward + axis[None, :, None] * right - vertical[:, None, None] * up)
    t = np.max((1 - eye) / ray, axis=-1, keepdims=True)
    point = eye + ray * t
    for _ in range(8):
        delta = point - np.clip(point, -0.95, 0.95)
        distance = np.linalg.norm(delta, axis=-1, keepdims=True) - 0.05
        point += ray * distance
    delta = point - np.clip(point, -0.95, 0.95)
    mask = np.linalg.norm(delta, axis=-1) < 0.0505
    p = point[mask]
    n = _unit(delta[mask])
    view = -ray[mask]
    face = np.argmax(n, axis=1)
    tangent = np.eye(3, dtype=np.float32)[[2, 0, 0]][face]
    tangent[face == 0] *= -1
    bitangent = np.cross(np.eye(3, dtype=np.float32)[face], tangent)
    uv = np.stack([(p * tangent).sum(1), -(p * bitangent).sum(1)], axis=1) * 0.5 + 0.5

    def sample(key, default):
        if key not in maps:
            return np.asarray(default, dtype=np.float32)
        pixels = maps[key]
        x, y = (
            (np.clip(uv, 0, 0.999999) * [pixels.shape[1], pixels.shape[0]])
            .astype(int)
            .T
        )
        return pixels[y, x].astype(np.float32) / 255

    base = sample("basecolor", [0.6] * 3) ** 2.2
    rough = sample("roughness", [0.5])[..., :1]
    metal = sample("metallic", [0])[..., :1]
    ao = sample("ambientocclusion", [1])[..., :1]
    if "normal" in maps:
        local = sample("normal", []) * 2 - 1
        n = _unit(
            n * local[:, 2:3] + tangent * local[:, :1] - bitangent * local[:, 1:2]
        )
    angle = math.radians(24 + rotation)
    light = _unit(np.array([math.cos(angle), 0.72, math.sin(angle)], dtype=np.float32))
    diffuse = np.maximum(0, n @ light)[:, None]
    highlight = np.clip((n * _unit(view + light)).sum(1, keepdims=True), 0, 1) ** (
        4 + 80 * (1 - rough) ** 2
    )
    rgb = ao * (
        base * (0.45 + 0.85 * diffuse) * (1 - 0.55 * metal)
        + (0.04 * (1 - metal) + base * metal) * highlight * (1 - rough * 0.7)
    )
    canvas = np.full(ray.shape, 33, dtype=np.uint8)
    # Smooth highlight roll-off keeps the lit side readable under positive exposure.
    linear = rgb * 2**exposure
    linear = np.minimum(linear, 0.72) + 0.28 * (
        1 - np.exp(-np.maximum(linear - 0.72, 0) / 0.28)
    )
    canvas[mask] = np.clip(linear ** (1 / 2.2) * 255, 0, 255).astype(np.uint8)
    return canvas


def load_material_maps(client, state_dir, gid, iid, revision, channels):
    summary = client.call(
        "workspace.get_graph_summary",
        {"graph_id": gid, "internal_preflight": True},
        instance_id=iid,
        timeout_sec=30,
    )
    if summary["graph_id"] != gid or not summary["revision"]:
        raise BridgeRPCError(
            ErrorCode.STALE_TARGET, "STALE_TARGET", "Invalid material snapshot."
        )
    iid = iid or summary["instance_id"]
    revision = revision or summary["revision"]

    def check(info):
        if (info["instance_id"], info["graph_id"], info["revision"]) != (
            iid,
            gid,
            revision,
        ):
            raise BridgeRPCError(
                ErrorCode.STALE_TARGET,
                "STALE_TARGET",
                "Graph changed during material review.",
            )

    check(summary)
    incoming = {
        e["to_node"]: e
        for e in summary["connections"]
        if e["to_pin"] == "inputNodeOutput"
    }
    maps = {}
    sources = {}
    for output in summary["outputs"]:
        edge = incoming.get(output["node_id"])
        if not edge:
            continue
        usages = [
            u
            for u in output.get("usages") or []
            if isinstance(u, dict) and u.get("name")
        ]
        if len(usages) > 1 or (
            usages
            and str(usages[0].get("components") or "RGBA").upper()
            not in ("RGBA", "RGB", "L")
        ):
            continue
        for name in [usages[0]["name"] if usages else output.get("identifier")]:
            key = "".join(c for c in str(name).lower() if c.isalnum())
            key = {
                "ao": "ambientocclusion",
                "metalness": "metallic",
                "albedo": "basecolor",
            }.get(key, key)
            if key not in channels:
                continue
            if key in maps:
                raise BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    f"Multiple {key} outputs.",
                )
            source = (edge["from_node"], edge["from_pin"])
            if source in sources:
                maps[key] = sources[source]
                break
            info = client.call(
                "preview.export_node_texture",
                {
                    "graph_id": gid,
                    "node_id": edge["from_node"],
                    "output_pin": edge["from_pin"],
                    "max_compute_size": 2048,
                },
                instance_id=iid,
                timeout_sec=95,
            )
            im = load_preview_pil_and_cleanup(
                state_dir=state_dir,
                instance_id=iid,
                relative_path=info["relative_path"],
            )
            check(info)
            sources[source] = im
            maps[key] = im
            break
    return summary, maps
