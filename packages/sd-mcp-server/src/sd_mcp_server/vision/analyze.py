from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

import numpy as np
from numpy.lib import format as np_format

from ..protocol import BridgeRPCError, ErrorCode

MAX_NPY_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB payload, matching the plugin
MAX_NPY_HEADER_BYTES = 10_000
MAX_NPY_PIXELS = 4096 * 4096
ALLOWED_NPY_DTYPES = frozenset({np.dtype("<u1"), np.dtype("<u2"), np.dtype("<f2"), np.dtype("<f4")})


def _validate_private_npy_file(
    state_dir: Path,
    instance_id: str,
    relative_path: str,
) -> tuple[Path, Path]:
    safe_iid = "".join(ch for ch in instance_id if ch.isalnum() or ch in ("_", "-"))
    if safe_iid != instance_id or not safe_iid:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Invalid instance_id for NPY handoff: {instance_id!r}",
        )

    tmp_root = (state_dir / "tmp" / safe_iid).resolve()
    if not re.fullmatch(r"npy_[0-9a-f]{16}/texture[.]npy", relative_path):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Illegal NPY relative path: {relative_path!r}",
        )

    rel = Path(relative_path)
    candidate = tmp_root / rel
    if candidate.is_symlink() or candidate.parent.is_symlink():
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "Refusing to read symlinked NPY file.",
        )

    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(tmp_root)
    except ValueError as exc:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "NPY file resolves outside instance private temporary directory.",
        ) from exc

    req_dir = (tmp_root / rel.parts[0]).resolve()
    try:
        req_dir.relative_to(tmp_root)
    except ValueError as exc:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "NPY request directory escapes tmp root.",
        ) from exc

    if resolved != candidate or not resolved.is_file():
        raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid NPY target.")
    return resolved, req_dir


def load_validated_npy(
    file_path: Path,
    *,
    expected_shape: Optional[list[int]] = None,
) -> np.ndarray:
    """Strictly validate NPY v1.0 header, dtype, shape, and exact byte length before loading."""
    try:
        with file_path.open("rb") as fh:
            return _read_npy(fh, expected_shape)
    except (ValueError, EOFError, OSError, SyntaxError) as exc:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", "Invalid NPY file."
        ) from exc


def _read_npy(fh, expected_shape):
    file_size = os.fstat(fh.fileno()).st_size
    if file_size <= 10 or file_size > MAX_NPY_FILE_BYTES + 10 + MAX_NPY_HEADER_BYTES:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"NPY file size ({file_size} bytes) outside allowed limit.",
        )

    version = np_format.read_magic(fh)
    if version != (1, 0):
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Unsupported NPY version {version}; expected (1, 0).",
        )
    shape, fortran_order, dtype = np_format.read_array_header_1_0(fh, max_header_size=MAX_NPY_HEADER_BYTES)
    header_end = fh.tell()

    if fortran_order:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            "Refusing Fortran-order NPY file; expected C-contiguous layout.",
        )
    if dtype.hasobject or dtype not in ALLOWED_NPY_DTYPES:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Disallowed NPY dtype {dtype!r}.",
        )
    if len(shape) != 3 or any(d <= 0 for d in shape):
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Expected 3D (H, W, C) NPY shape, got {shape!r}.",
        )
    h, w, c = shape
    if h * w > MAX_NPY_PIXELS or c > 4:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"NPY dimensions {shape!r} exceed analysis budget.",
        )
    if expected_shape is not None and list(shape) != list(expected_shape):
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"NPY header shape {list(shape)} does not match RPC metadata {expected_shape}.",
        )

    expected_data_bytes = int(h) * int(w) * int(c) * int(dtype.itemsize)
    actual_data_bytes = file_size - header_end
    if expected_data_bytes > MAX_NPY_FILE_BYTES or actual_data_bytes != expected_data_bytes:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Truncated or oversized NPY payload: expected {expected_data_bytes} bytes, got {actual_data_bytes}.",
        )

    payload = fh.read(expected_data_bytes)
    if len(payload) != expected_data_bytes or fh.read(1):
        raise ValueError("File changed while reading NPY data")
    return np.frombuffer(payload, dtype=dtype).reshape(shape)


def _normalize_array(arr: np.ndarray) -> tuple[np.ndarray, bool, dict[str, int]]:
    """Convert raw NPY array to float32 [0, 1] for integer inputs; preserve raw floats & count NaN/Inf."""
    is_float = np.issubdtype(arr.dtype, np.floating)
    if is_float:
        f32 = arr.astype(np.float32, copy=False)
        nan_count = int(np.isnan(f32).sum())
        inf_count = int(np.isinf(f32).sum())
        return f32, True, {"nan_count": nan_count, "inf_count": inf_count}

    scale = 65535.0 if arr.dtype == np.dtype("<u2") else 255.0
    f32 = arr.astype(np.float32)
    f32 /= np.float32(scale)
    return f32, False, {"nan_count": 0, "inf_count": 0}


def _reorder_channels(arr: np.ndarray, channel_order: list[str]) -> tuple[np.ndarray, list[str]]:
    if channel_order == ["B", "G", "R"]:
        return arr[:, :, [2, 1, 0]], ["R", "G", "B"]
    if channel_order == ["B", "G", "R", "A"]:
        return arr[:, :, [2, 1, 0, 3]], ["R", "G", "B", "A"]
    return arr, list(channel_order)


def _check_histogram(
    arr: np.ndarray, channel_names: list[str], is_float: bool, non_finite: dict[str, int]
) -> dict[str, Any]:
    channels: dict[str, Any] = {}
    warnings: list[str] = []
    for idx, name in enumerate(channel_names):
        ch = arr[:, :, idx]
        finite_mask = np.isfinite(ch)
        finite_vals = ch[finite_mask].astype(np.float64)
        if finite_vals.size == 0:
            channels[name] = {"all_non_finite": True}
            warnings.append(f"Channel {name} contains no finite pixels.")
            continue
        p05, p50, p95 = np.percentile(finite_vals, [5, 50, 95])
        c_min = float(np.min(finite_vals))
        c_max = float(np.max(finite_vals))
        c_std = float(np.std(finite_vals))
        clip_zero = float(np.mean(finite_vals <= 0.0) * 100.0)
        clip_one = float(np.mean(finite_vals >= 1.0) * 100.0)
        channels[name] = {
            "min": round(c_min, 5),
            "max": round(c_max, 5),
            "mean": round(float(np.mean(finite_vals)), 5),
            "std": round(c_std, 5),
            "p05": round(float(p05), 5),
            "p50": round(float(p50), 5),
            "p95": round(float(p95), 5),
            "clip_zero_pct": round(clip_zero, 2),
            "clip_one_pct": round(clip_one, 2),
        }
        if c_std < 1e-4 and name != "A":
            warnings.append(f"Channel {name} is nearly constant (std={c_std:.5f}).")

    if is_float and (non_finite["nan_count"] > 0 or non_finite["inf_count"] > 0):
        warnings.append(
            f"Detected non-finite float samples: nan={non_finite['nan_count']}, inf={non_finite['inf_count']}."
        )

    return {
        "channels": channels,
        "float_finiteness_verified": is_float,
        "non_finite": non_finite,
        "warnings": warnings,
    }


def _mean_diff(image: np.ndarray, axis: int) -> float:
    # Limit temporary storage, including on large integer textures normalized to float32.
    rows = np.moveaxis(image, axis, 0)
    total = 0.0
    for start in range(0, len(rows) - 1, 64):
        chunk = rows[start : start + 65]
        delta = np.subtract(chunk[1:], chunk[:-1], dtype=np.float64)
        total += float(np.abs(delta, out=delta).sum())
    return total / rows[1:].size


def _check_tiling(arr: np.ndarray) -> dict[str, Any]:
    h, w, c = arr.shape
    if h < 4 or w < 4:
        return {"skipped": True, "reason": "Texture smaller than 4x4."}
    rgb = arr[:, :, : min(3, c)]
    if not np.isfinite(rgb).all():
        return {"likely_seamless": False, "skipped": True, "reason": "Non-finite texture samples."}
    safe = rgb

    # X-seam: left edge vs right edge compared to interior horizontal step
    x_border = np.abs(safe[:, 0, :].astype(np.float64) - safe[:, -1, :])

    x_border_mean = float(np.mean(x_border))
    x_inner_mean = _mean_diff(safe, 1)
    x_ratio = (
        (x_border_mean / x_inner_mean) if x_inner_mean > 1e-6 else (0.0 if x_border_mean < 1e-6 else 999.0)
    )

    # Y-seam: top edge vs bottom edge compared to interior vertical step
    y_border = np.abs(safe[0, :, :].astype(np.float64) - safe[-1, :, :])

    y_border_mean = float(np.mean(y_border))
    y_inner_mean = _mean_diff(safe, 0)
    y_ratio = (
        (y_border_mean / y_inner_mean) if y_inner_mean > 1e-6 else (0.0 if y_border_mean < 1e-6 else 999.0)
    )

    warnings: list[str] = []
    if x_border_mean > 0.02 and x_ratio > 2.5:
        warnings.append(
            f"Potential horizontal (X) tiling seam detected (border/interior ratio={x_ratio:.2f})."
        )
    if y_border_mean > 0.02 and y_ratio > 2.5:
        warnings.append(f"Potential vertical (Y) tiling seam detected (border/interior ratio={y_ratio:.2f}).")

    return {
        "x_border_diff_mean": round(x_border_mean, 5),
        "x_interior_diff_mean": round(x_inner_mean, 5),
        "x_seam_ratio": round(min(x_ratio, 999.0), 3),
        "y_border_diff_mean": round(y_border_mean, 5),
        "y_interior_diff_mean": round(y_inner_mean, 5),
        "y_seam_ratio": round(min(y_ratio, 999.0), 3),
        "likely_seamless": len(warnings) == 0,
        "warnings": warnings,
    }


def _check_normal(arr: np.ndarray, is_float: bool, non_finite: dict[str, int]) -> dict[str, Any]:
    if arr.shape[2] < 3:
        return {
            "valid": False,
            "reason": f"Normal map audit requires >= 3 channels (RGB), got {arr.shape[2]}.",
        }
    rgb = arr[:, :, :3]
    count = deviating = inverted = 0
    total_length = total_z = 0.0
    minimum, maximum = float("inf"), 0.0
    for start in range(0, len(rgb), 64):
        chunk = rgb[start : start + 64]
        vectors = chunk[np.isfinite(chunk).all(axis=2)].astype(np.float64)
        if not len(vectors):
            continue
        vectors *= 2
        vectors -= 1
        lengths = np.linalg.norm(vectors, axis=1)
        count += len(lengths)
        deviating += int(np.count_nonzero(np.abs(lengths - 1.0) > 0.1))
        inverted += int(np.count_nonzero(vectors[:, 2] <= 0))
        total_z += float(vectors[:, 2].sum())
        total_length += float(lengths.sum())
        minimum = min(minimum, float(lengths.min()))
        maximum = max(maximum, float(lengths.max()))
    if not count:
        return {"valid": False, "reason": "No finite RGB pixels found."}

    unit_dev_pct = 100 * deviating / count
    z_neg_pct = 100 * inverted / count
    mean_z = total_z / count

    warnings: list[str] = []
    if unit_dev_pct > 5.0:
        warnings.append(
            f"{unit_dev_pct:.1f}% of normal vectors deviate >0.1 from unit length before normalization."
        )
    if z_neg_pct > 0.5:
        warnings.append(
            f"{z_neg_pct:.1f}% of normal vectors have Z <= 0 (inverted or extreme tangent normal)."
        )
    if not is_float:
        warnings.append(
            "Source texture was integer-quantized; cannot prove source floating-point finiteness."
        )

    return {
        "valid": unit_dev_pct <= 5.0
        and z_neg_pct <= 0.5
        and non_finite["nan_count"] == 0
        and non_finite["inf_count"] == 0,
        "mean_length": round(total_length / count, 5),
        "min_length": round(minimum, 5),
        "max_length": round(maximum, 5),
        "unit_deviation_gt_0_1_pct": round(unit_dev_pct, 2),
        "z_non_positive_pct": round(z_neg_pct, 2),
        "mean_z": round(mean_z, 5),
        "y_convention": "unverified (check DirectX -Y vs OpenGL +Y against target engine)",
        "float_finiteness_verified": is_float,
        "warnings": warnings,
    }


def _check_pbr_range(arr: np.ndarray, channel_names: list[str]) -> dict[str, Any]:
    samples = arr[:, :, 0] if channel_names[0] == "L" else arr[:, :, :3]
    finite = samples[np.isfinite(samples)]
    if finite.size == 0:
        return {"warnings": ["No finite pixels available for PBR range evaluation."]}
    c = arr.shape[2]
    hints: list[str] = []
    if c == 1 or channel_names[0] == "L":
        mean_v = float(np.mean(finite, dtype=np.float64))
        std_v = float(np.std(finite, dtype=np.float64))
        return {"channel_kind": "scalar", "mean": round(mean_v, 4), "std": round(std_v, 4), "hints": hints}

    rgb = arr[:, :, :3]
    lum = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]
    lum_f = lum[np.isfinite(lum)]
    mean_l = float(np.mean(lum_f, dtype=np.float64)) if lum_f.size else 0.0
    return {"channel_kind": "color", "mean_luminance": round(mean_l, 4), "hints": hints}


def _largest_square(mask: np.ndarray, tiled: bool) -> dict[str, Any]:
    """Locate a broad patch without first requiring intact banks on either side."""
    count = int(np.count_nonzero(mask))
    result = {"active_pixels": count}
    if not count:
        return {**result, "state": "empty"}
    if count == mask.size:
        # There is no observed surrounding surface from which to infer a width.
        return {**result, "state": "full"}

    # Each True marks the upper left corner of a filled square of side n.
    # Four such squares displaced by s <= n cover a square of side n+s.
    # Double until the first miss, then refine with successively smaller steps.
    side = step = 1
    limit = min(mask.shape)
    origins = mask
    while step:
        if side + step <= limit:
            if tiled:
                rows = origins & np.roll(origins, -step, axis=1)
                larger = rows & np.roll(rows, -step, axis=0)
            else:
                rows = origins[:, :-step] & origins[:, step:]
                larger = rows[:-step] & rows[step:]
            if larger.any():
                origins = larger
                side += step
                if side == 2 * step:
                    step *= 2
                    continue
        step //= 2

    y, x = map(int, np.unravel_index(origins.argmax(), origins.shape))
    h, w = mask.shape
    return {
        **result,
        "state": "partial",
        "square_px": side,
        "origin_xy": [x, y],
        "tied_origins": int(np.count_nonzero(origins)),
        "mask_touches_border": bool(
            mask[0].any() or mask[-1].any() or mask[:, 0].any() or mask[:, -1].any()
        ),
        "square_wraps": x + side > w or y + side > h,
    }


def _check_opening(arr: np.ndarray, tiled: bool) -> dict[str, Any]:
    """Screen a white-open scalar mask. No material-specific pass/fail cutoff."""
    if arr.shape[2] != 1 or not np.isfinite(arr).all() or arr.min() < 0 or arr.max() > 1:
        return {"skipped": True, "reason": "Use a finite single-channel opening mask in [0,1]."}
    return {
        "tiled": tiled,
        "metric": "largest filled axis-aligned square, not physical crack width",
        "levels": [
            {"above": level, **_largest_square(arr[:, :, 0] > level, tiled)}
            for level in (0.25, 0.5, 0.75)
        ],
    }


def analyze_npy_array(
    arr: np.ndarray,
    *,
    checks: list[str],
    channel_order: Optional[list[str]] = None,
    pixel_format: str = "unknown",
    color_space: str = "raw_linear_data",
) -> dict[str, Any]:
    """Run quantitative texture QA checks on a loaded (H, W, C) numpy array."""
    c = arr.shape[2]
    default_order = (
        ["L"] if c == 1 else (["L", "A"] if c == 2 else (["R", "G", "B"] if c == 3 else ["R", "G", "B", "A"]))
    )
    order = list(channel_order if channel_order is not None else default_order)
    if order != default_order and not (c >= 3 and order == ["B", "G", "R"] + default_order[3:]):
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", "Invalid NPY channel order."
        )
    reordered, names = _reorder_channels(arr, order)
    norm, is_float, non_finite = _normalize_array(reordered)

    report: dict[str, Any] = {
        "data_source": "raw_npy_v1",
        "dtype": str(arr.dtype),
        "pixel_format": pixel_format,
        "color_space": color_space,
        "original_size": [int(arr.shape[1]), int(arr.shape[0])],
        "channels": names,
        "checks": {},
    }

    for check in dict.fromkeys(checks):
        if check == "histogram":
            report["checks"]["histogram"] = _check_histogram(norm, names, is_float, non_finite)
        elif check == "tiling":
            report["checks"]["tiling"] = _check_tiling(norm)
        elif check == "normal":
            report["checks"]["normal"] = _check_normal(norm, is_float, non_finite)
        elif check == "pbr_range":
            report["checks"]["pbr_range"] = _check_pbr_range(norm, names)
        elif check in ("opening", "opening_tiled"):
            report["checks"][check] = _check_opening(norm, check == "opening_tiled")

    return report


def load_and_analyze_npy_handoff(
    *,
    state_dir: Path,
    instance_id: str,
    relative_path: str,
    checks: list[str],
    expected_shape: Optional[list[int]] = None,
    channel_order: Optional[list[str]] = None,
    pixel_format: str = "unknown",
    color_space: str = "raw_linear_data",
) -> dict[str, Any]:
    arr = read_npy_handoff(state_dir, instance_id, relative_path, expected_shape)
    return analyze_npy_array(arr, checks=checks, channel_order=channel_order,
                             pixel_format=pixel_format, color_space=color_space)


def read_npy_handoff(state_dir, instance_id, relative_path, expected_shape):
    file_path, req_dir = _validate_private_npy_file(state_dir, instance_id, relative_path)
    try:
        return load_validated_npy(file_path, expected_shape=expected_shape)
    finally:
        try:
            file_path.unlink(missing_ok=True)
            req_dir.rmdir()
        except OSError:
            pass
