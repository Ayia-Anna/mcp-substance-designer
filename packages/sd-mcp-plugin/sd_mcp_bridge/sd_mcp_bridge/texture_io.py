from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
import secrets
import shutil
import struct
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .instances import (
    _restrict_dir_permissions,
    _restrict_file_permissions,
    get_state_dir,
)
from .protocol import BridgeRPCError, ErrorCode
from .sd_env import SDEnv, check_compute_budget
from .sd_value_codec import SDValueCodec
from .sdk_errors import SDK_ERRORS

DEFAULT_MAX_COMPUTE_RESOLUTION = 2048
TEMP_FILE_TTL_SECONDS = 900.0  # 15 minutes
MAX_RAW_NPY_BYTES = 64 * 1024 * 1024  # 64 MiB

# Map SBSPixelFormat enum name -> (numpy_dtype_descr, channels, bytes_per_pixel, channel_order)
PIXEL_FORMAT_MAP: dict[str, tuple[str, int, int, list[str]]] = {
    "LUM8": ("<u1", 1, 1, ["L"]),
    "LUMALPHA8": ("<u1", 2, 2, ["L", "A"]),
    "RGB8": ("<u1", 3, 3, ["R", "G", "B"]),
    "BGR8": ("<u1", 3, 3, ["B", "G", "R"]),
    "RGBA8": ("<u1", 4, 4, ["R", "G", "B", "A"]),
    "BGRA8": ("<u1", 4, 4, ["B", "G", "R", "A"]),
    "LUM16": ("<u2", 1, 2, ["L"]),
    "LUMALPHA16": ("<u2", 2, 4, ["L", "A"]),
    "RGB16": ("<u2", 3, 6, ["R", "G", "B"]),
    "RGBA16": ("<u2", 4, 8, ["R", "G", "B", "A"]),
    "LUM16F": ("<f2", 1, 2, ["L"]),
    "LUMALPHA16F": ("<f2", 2, 4, ["L", "A"]),
    "RGB16F": ("<f2", 3, 6, ["R", "G", "B"]),
    "RGBA16F": ("<f2", 4, 8, ["R", "G", "B", "A"]),
    "LUM32F": ("<f4", 1, 4, ["L"]),
    "LUMALPHA32F": ("<f4", 2, 8, ["L", "A"]),
    "RGB32F": ("<f4", 3, 12, ["R", "G", "B"]),
    "RGBA32F": ("<f4", 4, 16, ["R", "G", "B", "A"]),
}


def encode_npy_v1(raw_bytes: bytes, shape: tuple[int, ...], descr: str) -> bytes:
    """Serialize C-contiguous array bytes into standard NumPy NPY v1.0 using stdlib only."""
    header_dict = f"{{'descr': {descr!r}, 'fortran_order': False, 'shape': {shape!r}, }}"
    header_bytes = header_dict.encode("latin1")
    # Magic (6) + version (2) + header_len (2) = 10 bytes; pad header+newline to 64-byte multiple.
    total_prefix = 10 + len(header_bytes) + 1
    pad_len = (64 - (total_prefix % 64)) % 64
    full_header = header_bytes + (b" " * pad_len) + b"\n"
    if len(full_header) > 65535:
        raise ValueError("NPY v1.0 header exceeds 65535 bytes")
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(full_header)) + full_header + raw_bytes


def copy_texture_pixels_to_npy_bytes(texture: Any) -> tuple[bytes, dict[str, Any]]:
    """Copy contiguous pixel bytes from a live SDTexture on the main thread (supports negative rowPitch)."""
    for attr in ("getSize", "getPixelFormat", "getPixelBufferAddress", "getRowPitch"):
        if not hasattr(texture, attr):
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                f"SDTexture is missing required method '{attr}' for high-precision NPY export.",
            )

    size = texture.getSize()
    width, height = int(size.x), int(size.y)
    if width <= 0 or height <= 0:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Invalid texture dimensions: {width}x{height}",
        )

    fmt_obj = texture.getPixelFormat()
    fmt_name = getattr(fmt_obj, "name", str(fmt_obj))
    if fmt_name not in PIXEL_FORMAT_MAP:
        raise BridgeRPCError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            "UNSUPPORTED_CAPABILITY",
            f"Unsupported SDTexture pixel format '{fmt_name}' for NPY export (refusing silent PNG downgrade).",
            data={"pixel_format": fmt_name},
        )

    descr, channels, bpp, channel_order = PIXEL_FORMAT_MAP[fmt_name]
    row_bytes = width * bpp
    total_bytes = row_bytes * height
    if total_bytes > MAX_RAW_NPY_BYTES:
        raise BridgeRPCError(
            ErrorCode.COMPUTE_FAILED,
            "COMPUTE_FAILED",
            f"Texture raw buffer ({total_bytes} bytes) exceeds NPY handoff limit ({MAX_RAW_NPY_BYTES} bytes).",
        )

    base_addr = int(texture.getPixelBufferAddress())
    row_pitch = int(texture.getRowPitch())
    if base_addr == 0:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            "SDTexture returned null pixel buffer address.",
        )
    if abs(row_pitch) < row_bytes:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Invalid SDTexture rowPitch ({row_pitch}) smaller than row byte width ({row_bytes}).",
        )

    # Copy row by row using signed row_pitch (handles both positive and negative row_pitch and strips padding).
    out = bytearray(total_bytes)
    for y in range(height):
        row_addr = base_addr + (y * row_pitch)
        if row_addr <= 0:
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                "Computed negative/null scanline address from SDTexture rowPitch.",
            )
        row_slice = ctypes.string_at(row_addr, row_bytes)
        offset = y * row_bytes
        out[offset : offset + row_bytes] = row_slice

    shape = (height, width, channels)
    npy_bytes = encode_npy_v1(bytes(out), shape=shape, descr=descr)
    meta = {
        "shape": [height, width, channels],
        "dtype": descr,
        "pixel_format": fmt_name,
        "channel_order": channel_order,
        "original_size": [width, height],
        "color_space": "raw_linear_data",
        "bytes": len(npy_bytes),
    }
    return npy_bytes, meta


def get_preview_tmp_root(instance_id: str, state_dir: Optional[Path] = None) -> Path:
    base = (state_dir or get_state_dir()) / "tmp" / instance_id
    base.mkdir(parents=True, exist_ok=True)
    _restrict_dir_permissions(base)
    return base


def cleanup_expired_previews(
    instance_id: str, state_dir: Optional[Path] = None, ttl_sec: float = TEMP_FILE_TTL_SECONDS
) -> int:
    root = get_preview_tmp_root(instance_id, state_dir=state_dir)
    now = time.time()
    removed = 0
    for child in list(root.iterdir()):
        try:
            age = now - child.stat().st_mtime
            if age > ttl_sec:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def _find_output_property(node: Any, output_pin: Optional[str], prop_cat: Any) -> Any:
    props = list(node.getProperties(prop_cat.Output) or [])
    if not props and hasattr(node, "getDefinition"):
        defn = node.getDefinition()
        if defn is not None:
            props = list(defn.getProperties(prop_cat.Output) or [])

    if not props:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Node '{node.getIdentifier()}' exposes no output properties.",
            data={"node_id": str(node.getIdentifier()), "attempted": ["inspect_outputs"]},
        )

    if output_pin is None:
        if len(props) != 1:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "Specify output_pin for a multi-output node.",
                data={"available_outputs": [p.getId() for p in props]},
            )
        return props[0]

    for p in props:
        if str(p.getId()) == output_pin:
            return p

    available = [str(p.getId()) for p in props]
    raise BridgeRPCError(
        ErrorCode.PROPERTY_NOT_FOUND,
        "PROPERTY_NOT_FOUND",
        f"Output pin '{output_pin}' not found on node '{node.getIdentifier()}'.",
        data={"node_id": str(node.getIdentifier()), "available_outputs": available},
    )


def _extract_sd_texture(node: Any, prop: Any) -> Any:
    sd_val = node.getPropertyValue(prop)
    if sd_val is None:
        return None
    if hasattr(sd_val, "get"):
        tex = sd_val.get()
        if tex is not None and hasattr(tex, "save"):
            return tex
    return None


@contextmanager
def isolated_graph(env, graph, directory):
    """Yield only a graph owned by a private, temporary package."""
    mgr = env.get_package_mgr()
    source = graph.getPackage()
    if source is None or not hasattr(mgr, "saveCopyOfPackageAs"):
        raise ValueError("Host cannot save an isolated copy")
    path = directory / "probe.sbs"
    mgr.saveCopyOfPackageAs(source, str(path))
    copy = mgr.loadUserPackage(str(path), False, False)
    if copy is None or copy is source or Path(copy.getFilePath()).resolve() != path.resolve():
        # Neither mutate nor unload an existing user package returned by the host.
        raise ValueError("Could not confirm ownership of the isolated package")
    try:
        # Designer includes the source package UID in ?dependency=...
        # Resolving that full URL on the copy can return the original graph.
        local_url = graph.getUrl().partition("?")[0]
        target = copy.findResourceFromUrl(local_url)
        if (
            target is None
            or target is graph
            or Path(target.getPackage().getFilePath()).resolve() != path.resolve()
        ):
            raise ValueError("Isolated graph was not found in the temporary package")
        yield target
    finally:
        mgr.unloadUserPackage(copy)


def _save_isolated_preview(env, graph, node, pin_id, prop_cat, directory, save_fn):
    with isolated_graph(env, graph, directory) as target:
        clone = target.getNodeFromId(str(node.getIdentifier()))
        if clone is None:
            raise ValueError("Node missing from isolated graph")
        probe = target.newNode("sbs::compositing::output")
        if clone.newPropertyConnectionFromId(pin_id, probe, "inputNodeOutput") is None:
            raise ValueError("Probe connection failed")
        target.compute()
        # Read the requested instance output, not an arbitrary Output-node pin.
        texture = _extract_sd_texture(clone, _find_output_property(clone, pin_id, prop_cat))
        if texture is None:
            raise ValueError("Isolated output did not produce a texture")
        return save_fn(texture)


def _save_texture(texture, staging):
    size = texture.getSize()
    fmt = texture.getPixelFormat()
    texture.save(str(staging))
    return [int(size.x), int(size.y)], getattr(fmt, "name", str(fmt))


def _save_texture_npy(texture, staging: Path) -> dict[str, Any]:
    npy_bytes, meta = copy_texture_pixels_to_npy_bytes(texture)
    staging.write_bytes(npy_bytes)
    return meta


def export_node_preview_png(
    *,
    env: SDEnv,
    graph: Any,
    node: Any,
    output_pin: Optional[str],
    instance_id: str,
    graph_revision: str,
    max_compute_size: int = DEFAULT_MAX_COMPUTE_RESOLUTION,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Evaluate a node's output texture using the 3-tier strategy and save PNG atomically."""
    cleanup_expired_previews(instance_id, state_dir=state_dir)

    check_compute_budget(graph, max_compute_size, env, SDValueCodec(env))

    prop_cat = env.get_property_category()
    out_prop = _find_output_property(node, output_pin, prop_cat)
    pin_id = str(out_prop.getId())

    attempted: list[str] = []
    evaluation_mode = "direct_compute"

    # Tier 1: compute current graph and read SDValueTexture directly.
    attempted.append("direct_compute")
    try:
        graph.compute()
    except SDK_ERRORS as exc:
        raise BridgeRPCError(
            ErrorCode.COMPUTE_FAILED,
            "COMPUTE_FAILED",
            f"Graph compute failed: {exc}",
        ) from exc

    sd_texture = _extract_sd_texture(node, out_prop)
    req_id = f"prev_{secrets.token_hex(8)}"
    tmp_root = get_preview_tmp_root(instance_id, state_dir=state_dir)
    req_dir = tmp_root / req_id
    req_dir.mkdir(mode=0o700)
    _restrict_dir_permissions(req_dir)

    staging_file = req_dir / "preview.staging.png"
    final_file = req_dir / "preview.png"
    try:
        if sd_texture is None:
            evaluation_mode = "isolated_copy_probe_output"
            attempted.append(evaluation_mode)
            with tempfile.TemporaryDirectory(dir=req_dir) as directory:
                size, pixel_format = _save_isolated_preview(
                    env,
                    graph,
                    node,
                    pin_id,
                    prop_cat,
                    Path(directory),
                    lambda tex: _save_texture(tex, staging_file),
                )
        else:
            size, pixel_format = _save_texture(sd_texture, staging_file)
        _restrict_file_permissions(staging_file)
        os.replace(staging_file, final_file)
    except SDK_ERRORS as exc:
        shutil.rmtree(req_dir, ignore_errors=True)
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Failed to save preview texture: {exc}",
            data={"node_id": str(node.getIdentifier()), "output_pin": pin_id, "attempted": attempted},
        ) from exc

    file_size = final_file.stat().st_size

    return {
        "request_id": req_id,
        "relative_path": f"{req_id}/preview.png",
        "node_id": str(node.getIdentifier()),
        "output_pin": pin_id,
        "revision": graph_revision,
        "original_size": size,
        "pixel_format": pixel_format,
        "color_space": "display_png",
        "evaluation_mode": evaluation_mode,
        "bytes": file_size,
    }


def export_node_texture_npy(
    *,
    env: SDEnv,
    graph: Any,
    node: Any,
    output_pin: Optional[str],
    instance_id: str,
    graph_revision: str,
    max_compute_size: int = DEFAULT_MAX_COMPUTE_RESOLUTION,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Export raw full-precision SDTexture pixels as NPY v1.0 for quantitative analysis."""
    cleanup_expired_previews(instance_id, state_dir=state_dir)
    check_compute_budget(graph, max_compute_size, env, SDValueCodec(env))

    prop_cat = env.get_property_category()
    out_prop = _find_output_property(node, output_pin, prop_cat)
    pin_id = str(out_prop.getId())

    attempted = ["direct_compute"]
    evaluation_mode = "direct_compute"
    try:
        graph.compute()
    except SDK_ERRORS as exc:
        raise BridgeRPCError(
            ErrorCode.COMPUTE_FAILED,
            "COMPUTE_FAILED",
            f"Graph compute failed: {exc}",
        ) from exc

    sd_texture = _extract_sd_texture(node, out_prop)
    req_id = f"npy_{secrets.token_hex(8)}"
    tmp_root = get_preview_tmp_root(instance_id, state_dir=state_dir)
    req_dir = tmp_root / req_id
    req_dir.mkdir(mode=0o700)
    _restrict_dir_permissions(req_dir)

    staging_file = req_dir / "texture.staging.npy"
    final_file = req_dir / "texture.npy"
    try:
        if sd_texture is None:
            evaluation_mode = "isolated_copy_probe_output"
            attempted.append(evaluation_mode)
            with tempfile.TemporaryDirectory(dir=req_dir) as directory:
                meta = _save_isolated_preview(
                    env,
                    graph,
                    node,
                    pin_id,
                    prop_cat,
                    Path(directory),
                    lambda tex: _save_texture_npy(tex, staging_file),
                )
        else:
            meta = _save_texture_npy(sd_texture, staging_file)
        _restrict_file_permissions(staging_file)
        os.replace(staging_file, final_file)
    except BridgeRPCError:
        shutil.rmtree(req_dir, ignore_errors=True)
        raise
    except SDK_ERRORS as exc:
        shutil.rmtree(req_dir, ignore_errors=True)
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Failed to export raw NPY texture: {exc}",
            data={"node_id": str(node.getIdentifier()), "output_pin": pin_id, "attempted": attempted},
        ) from exc

    return {
        "request_id": req_id,
        "relative_path": f"{req_id}/texture.npy",
        "node_id": str(node.getIdentifier()),
        "output_pin": pin_id,
        "revision": graph_revision,
        "evaluation_mode": evaluation_mode,
        **meta,
    }
