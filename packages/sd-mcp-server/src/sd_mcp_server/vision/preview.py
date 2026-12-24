from __future__ import annotations

import base64
import io
import re
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from ..protocol import BridgeRPCError, ErrorCode

MAX_PREVIEW_FILE_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_DECODED_PIXELS = 4096 * 4096  # 16M pixels


def _validate_private_preview_file(
    state_dir: Path,
    instance_id: str,
    relative_path: str,
) -> tuple[Path, Path]:
    """Validate relative preview path strictly inside `<state_dir>/tmp/<instance_id>/`."""
    safe_iid = "".join(ch for ch in instance_id if ch.isalnum() or ch in ("_", "-"))
    if safe_iid != instance_id or not safe_iid:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Invalid instance_id for preview handoff: {instance_id!r}",
        )

    tmp_root = (state_dir / "tmp" / safe_iid).resolve()
    rel = Path(relative_path)
    if not re.fullmatch(r"prev_[0-9a-f]{16}/preview[.]png", relative_path):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Illegal preview relative path: {relative_path!r}",
        )

    candidate = tmp_root / rel
    if candidate.is_symlink() or candidate.parent.is_symlink():
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "Refusing to read symlinked preview file.",
        )

    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(tmp_root)
    except ValueError as exc:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "Preview file resolves outside instance private temporary directory.",
        ) from exc

    # Request directory is the first path component under tmp_root
    req_dir = (tmp_root / rel.parts[0]).resolve()
    try:
        req_dir.relative_to(tmp_root)
    except ValueError as exc:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "Preview request directory escapes tmp root.",
        ) from exc

    if resolved != candidate or not resolved.is_file():
        raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid preview target")
    return resolved, req_dir


def _compute_png_approx_stats(img: Image.Image) -> dict[str, Any]:
    # Keep 16-bit grayscale values in range and avoid a full float image copy.
    scale = 65535 if img.mode in ("I", "I;16", "I;16B", "I;16L") else 255
    arr = np.asarray(img)
    if arr.ndim == 2:
        arr = arr[:, :, np.newaxis]
        channel_names = ["L"]
    elif arr.shape[2] == 3:
        channel_names = ["R", "G", "B"]
    elif arr.shape[2] == 4:
        channel_names = ["R", "G", "B", "A"]
    else:
        channel_names = [f"C{i}" for i in range(arr.shape[2])]

    channels: dict[str, Any] = {}
    for idx, name in enumerate(channel_names):
        ch = arr[:, :, idx].astype(np.float32)
        ch /= scale
        p05, p50, p95 = np.percentile(ch, [5, 50, 95])
        channels[name] = {
            "min": round(float(np.min(ch)), 4),
            "max": round(float(np.max(ch)), 4),
            "mean": round(float(np.mean(ch)), 4),
            "std": round(float(np.std(ch)), 4),
            "p05": round(float(p05), 4),
            "p50": round(float(p50), 4),
            "p95": round(float(p95), 4),
            "clip_zero_pct": round(float(np.mean(ch <= 0.0) * 100.0), 2),
            "clip_one_pct": round(float(np.mean(ch >= 1.0) * 100.0), 2),
        }

    return {
        "precision": "approximate_display_png",
        "mode": img.mode,
        "sampled_size": [img.width, img.height],
        "channels": channels,
    }


def load_preview_image_and_stats(
    *,
    state_dir: Path,
    instance_id: str,
    relative_path: str,
    preview_size: int = 512,
    include_stats: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Read, validate, resize, base64-encode, optionally analyze, and clean up preview PNG."""
    file_path, req_dir = _validate_private_preview_file(state_dir, instance_id, relative_path)
    try:
        file_bytes = file_path.stat().st_size
        if file_bytes <= 0 or file_bytes > MAX_PREVIEW_FILE_BYTES:
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Preview file size ({file_bytes} bytes) outside allowed limit.",
            )

        with Image.open(file_path, formats=["PNG"]) as im:
            if im.width * im.height > MAX_DECODED_PIXELS:
                raise BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"Preview image {im.width}x{im.height} exceeds decoded pixel budget.",
                )
            im.load()
            if im.mode == "P":
                im = im.convert("RGBA")
            stats = _compute_png_approx_stats(im) if include_stats else None
            max_dim = max(64, min(2048, int(preview_size)))
            if max(im.size) <= max_dim:
                png_bytes = file_path.read_bytes()
            else:
                im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                png_bytes = buf.getvalue()
            returned_size = list(im.size)

        encoded = base64.b64encode(png_bytes).decode("ascii")
        meta: dict[str, Any] = {
            "returned_size": returned_size,
            "returned_bytes": len(png_bytes),
        }
        if stats is not None:
            meta["stats"] = stats
        return encoded, meta
    finally:
        # Never recursively delete a directory supplied through RPC.
        try:
            file_path.unlink(missing_ok=True)
            req_dir.rmdir()
        except OSError:
            pass  # plugin TTL cleanup handles files still in use


def load_captured_viewport_image(
    *,
    state_dir: Path,
    instance_id: str,
    relative_path: str,
    reject_blank_3d: bool = False,
    max_width: int = 1024,
) -> tuple[str, dict[str, Any]]:
    """Validate, resize, base64-encode, and clean up a captured viewport PNG."""
    safe_iid = "".join(ch for ch in instance_id if ch.isalnum() or ch in ("_", "-"))
    if safe_iid != instance_id or not safe_iid:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Invalid instance_id for viewport capture: {instance_id!r}",
        )
    if not re.fullmatch(r"cap_[0-9a-f]{16}/capture[.]png", relative_path):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Illegal viewport capture relative path: {relative_path!r}",
        )

    tmp_root = (state_dir / "tmp" / safe_iid).resolve()
    rel = Path(relative_path)
    candidate = tmp_root / rel
    if candidate.is_symlink() or candidate.parent.is_symlink():
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "Refusing to read symlinked capture file.",
        )
    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(tmp_root)
    except ValueError as exc:
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            "Capture file resolves outside instance private temporary directory.",
        ) from exc
    req_dir = (tmp_root / rel.parts[0]).resolve()
    if resolved != candidate or not resolved.is_file():
        raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid capture target.")

    try:
        file_bytes = resolved.stat().st_size
        if file_bytes <= 0 or file_bytes > MAX_PREVIEW_FILE_BYTES:
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Capture file size ({file_bytes} bytes) outside allowed limit.",
            )
        with Image.open(resolved, formats=["PNG"]) as im:
            if im.width * im.height > MAX_DECODED_PIXELS:
                raise BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"Captured viewport {im.width}x{im.height} exceeds decoded pixel budget.",
                )
            im.load()
            # Also protect clients connected to older bridges that accept black PNGs.
            if reject_blank_3d:
                sample = im.resize((160, 120), Image.Resampling.NEAREST).crop((16, 24, 144, 96))
                rgba = np.asarray(sample.convert("RGBA"))
                visible = (rgba[:, :, 3] > 4) & (rgba[:, :, :3].max(axis=2) > 4)
                if visible.mean() < 0.05:
                    raise BridgeRPCError(
                        ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE",
                        "Designer returned a blank or transparent 3D viewport.",
                    )
            orig_size = list(im.size)
            cap_w = max(128, min(2048, int(max_width)))
            if im.width > cap_w:
                new_h = max(1, int(round(im.height * (cap_w / im.width))))
                im = im.resize((cap_w, new_h), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                png_bytes = buf.getvalue()
            else:
                png_bytes = resolved.read_bytes()
            returned_size = list(im.size)

        return base64.b64encode(png_bytes).decode("ascii"), {
            "original_size": orig_size,
            "returned_size": returned_size,
            "returned_bytes": len(png_bytes),
        }
    finally:
        try:
            resolved.unlink(missing_ok=True)
            req_dir.rmdir()
        except OSError:
            pass
