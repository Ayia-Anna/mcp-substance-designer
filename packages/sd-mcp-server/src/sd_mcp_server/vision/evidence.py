"""Full precision evidence, kept separate from preview PNGs."""

from itertools import groupby

import numpy as np
from PIL import Image

from ..protocol import BridgeRPCError, ErrorCode
from .analyze import (
    _normalize_array,
    _reorder_channels,
    _check_normal,
    _check_tiling,
    read_npy_handoff,
)

SCALARS = {
    "metallic",
    "roughness",
    "height",
    "opacity",
    "ambientocclusion",
    "specularlevel",
    "anisotropylevel",
    "anisotropyangle",
    "translucency",
}


def check_snapshot(snapshot, result):
    if any(
        not snapshot.get(k) or snapshot[k] != result.get(k)
        for k in ("instance_id", "graph_id", "revision")
    ):
        raise BridgeRPCError(
            ErrorCode.STALE_TARGET,
            "STALE_TARGET",
            "Graph changed during review. Retry.",
        )


def select(data, names, row):
    components = row["components"]
    if components not in ("RGB", "RGBA", "L"):
        if (
            not components
            or len(set(components)) != len(components)
            or set(components) - set(names)
        ):
            raise ValueError("Unavailable components")
        data = data[..., [names.index(c) for c in components]]
    if row["channel"] in SCALARS:
        if data.shape[-1] >= 3 and not all(
            np.array_equal(data[..., 0], data[..., i]) for i in (1, 2)
        ):
            raise ValueError("Ambiguous RGB scalar, declare a single component")
        return data[..., :1]
    return data[..., :3]


def measure(a, key, is_float=True):
    good = np.isfinite(a)
    x = a[good]
    result = dict(nonfinite=int(a.size - x.size), shape=list(a.shape), warnings=[])
    if not x.size:
        result["warnings"].append("No finite samples")
        return result
    result.update(
        min=float(x.min()),
        max=float(x.max()),
        mean=float(x.mean(dtype=np.float64)),
        constant=bool(good.all() and np.all(a == a[0, 0])),
        histogram_0_1=np.histogram(x, bins=8, range=(0, 1))[0].tolist(),
        outside_unit=int(((x < 0) | (x > 1)).sum()),
    )
    if result["nonfinite"]:
        result["warnings"].append("Contains nonfinite samples")
    if key in SCALARS - {"height"} and result["outside_unit"]:
        result["warnings"].append("Outside normalized range")
    if key == "metallic":
        result["coverage"] = dict(
            low=float(np.mean(x <= 0.05)),
            mixed=float(np.mean((x > 0.05) & (x < 0.95))),
            high=float(np.mean(x >= 0.95)),
        )
    if good.all():
        result["tiling"] = _check_tiling(a)
        if key == "normal" and a.shape[-1] == 3:
            result["normal"] = _check_normal(
                a, is_float, dict(nan_count=0, inf_count=0)
            )
    return result


def regions(samples, space):
    if "metallic" not in samples:
        return {}
    m = samples["metallic"][..., 0]
    result = {}
    for label, mask in [
        ("dielectric", m <= 0.05),
        ("mixed", (m > 0.05) & (m < 0.95)),
        ("metal", m >= 0.95),
    ]:
        mask &= np.isfinite(m)
        if not mask.any():
            continue
        region = result[label] = {"sample_count": int(mask.sum()), "warnings": []}
        for key in ("roughness", "basecolor"):
            if key not in samples:
                continue
            a = samples[key]
            if a.shape[:2] != m.shape:
                region["warnings"].append(key + " resolution mismatch")
                continue
            x = a[mask]
            x = x[np.isfinite(x).all(axis=1)]
            if not x.size:
                continue
            region[key] = x.mean(axis=0, dtype=np.float64).tolist()
            if (
                key != "basecolor"
                or x.shape[1] != 3
                or space not in ("srgb", "linear", "linear srgb")
            ):
                continue
            x = x.astype(np.float64)
            if space == "srgb":
                x = np.where(
                    x <= 0.04045, x / 12.92, ((x.clip(0) + 0.055) / 1.055) ** 2.4
                )
            y = x @ [0.2126, 0.7152, 0.0722]
            region["linear_luminance_mean"] = float(y.mean())
            if label == "metal" and np.mean(y < 0.1) > 0.5:
                region["warnings"].append(
                    "Dark metal reflectance, check color encoding and mask"
                )
            if label == "dielectric" and np.mean((y < 0.01) | (y > 0.9)) > 0.5:
                region["warnings"].append(
                    "Extreme dielectric albedo, verify declared encoding"
                )
    return result


def collect(client, state, snapshot, rows, display=()):
    iid, gid = snapshot["instance_id"], snapshot["graph_id"]
    images, samples = {}, {}
    space = ""
    connected = [r for r in rows if r["source"]]
    for (node, pin), group in groupby(
        sorted(connected, key=lambda r: r["source"]), lambda r: r["source"]
    ):
        group = list(group)
        try:
            info = client.call(
                "preview.export_node_npy",
                dict(graph_id=gid, node_id=node, output_pin=pin, max_compute_size=2048),
                instance_id=iid,
                timeout_sec=95,
            )
            arr = read_npy_handoff(state, iid, info["relative_path"], info.get("shape"))
            check_snapshot(snapshot, info)
            names = info["channel_order"]
            if len(names) != arr.shape[2] or names not in (
                ["L"],
                ["L", "A"],
                list("RGB"),
                list("RGBA"),
                list("BGR"),
                list("BGRA"),
            ):
                raise ValueError("Invalid channel order")
            arr, names = _reorder_channels(arr, names)
            data, is_float, _ = _normalize_array(arr)
            del arr
        except (BridgeRPCError, ValueError, OSError) as exc:
            if isinstance(exc, BridgeRPCError) and exc.code not in (
                ErrorCode.UNSUPPORTED_CAPABILITY,
                ErrorCode.PREVIEW_UNAVAILABLE,
                ErrorCode.COMPUTE_FAILED,
            ):
                raise
            for row in group:
                row["untested"] = str(exc)
            continue
        for row in group:
            key = row["channel"]
            try:
                a = select(data, names, row)
            except ValueError as exc:
                row["untested"] = str(exc)
                continue
            row["stats"] = measure(a, key, is_float)
            row["stats"]["pixel_format"] = info.get("pixel_format")
            if key in ("metallic", "roughness", "basecolor"):
                samples[key] = a
                if key == "basecolor":
                    space = str(row.get("color_space") or "").lower()
            if row["label"] in display:
                u = (np.nan_to_num(a).clip(0, 1) * 255).round().astype("uint8")
                if u.shape[2] == 2:
                    u = np.dstack((u, np.zeros_like(u[..., 0])))
                images[row["label"]] = Image.fromarray(
                    u[..., 0] if u.shape[2] == 1 else u
                ).convert("RGBA")
    return regions(samples, space), images
