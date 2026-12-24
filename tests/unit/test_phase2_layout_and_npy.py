from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from sd_mcp_bridge.texture_io import copy_texture_pixels_to_npy_bytes, encode_npy_v1
from sd_mcp_server.layout import LayoutCycleError, compute_dag_layout, compute_frame_bbox
from sd_mcp_server.protocol import BridgeRPCError, ErrorCode
from sd_mcp_server.vision import (
    analyze_npy_array,
    build_contact_sheet_png,
    load_validated_npy,
)
from tests.fakes import FakePixelFormat, FakeTexture


def test_dag_layout_non_overlapping_output_aligned_and_obstacle_avoidance() -> None:
    nodes = [
        {"id": "n_gen1", "is_output": False},
        {"id": "n_gen2", "is_output": False},
        {"id": "n_blend", "is_output": False},
        {"id": "n_levels", "is_output": False},
        {"id": "n_out1", "is_output": True},
        {"id": "n_out2", "is_output": True},
    ]
    edges = [
        ("n_gen1", "n_blend"),
        ("n_gen2", "n_blend"),
        ("n_blend", "n_levels"),
        ("n_levels", "n_out1"),
        ("n_gen1", "n_out2"),  # shorter path to an output -> should still align rightmost!
    ]
    obstacle = (0.0, 0.0, 128.0, 128.0)
    res = compute_dag_layout(nodes, edges, fixed_obstacles=[obstacle])

    pos = res["positions"]
    sizes = res["sizes"]
    # Both terminal Output nodes share rightmost X column
    assert pos["n_out1"][0] == pos["n_out2"][0]
    assert pos["n_gen1"][0] < pos["n_blend"][0] < pos["n_levels"][0] < pos["n_out1"][0]

    # Verify zero bounding box overlap across all placed nodes + fixed obstacle
    boxes = [obstacle] + [(pos[nid][0], pos[nid][1], sizes[nid][0], sizes[nid][1]) for nid in pos]
    for i in range(len(boxes)):
        ax, ay, aw, ah = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx, by, bw, bh = boxes[j]
            overlaps = not ((ax + aw) <= bx or (bx + bw) <= ax or (ay + ah) <= by or (by + bh) <= ay)
            assert not overlaps, f"Overlap between {boxes[i]} and {boxes[j]}"

    fpos, fsize = compute_frame_bbox(pos, sizes)
    assert fsize[0] > 0 and fsize[1] > 0 and fpos[0] < pos["n_gen1"][0]

    # Cycles must raise LayoutCycleError
    with pytest.raises(LayoutCycleError):
        compute_dag_layout(
            [{"id": "a"}, {"id": "b"}],
            [("a", "b"), ("b", "a")],
        )


@pytest.mark.parametrize("negative_pitch", [False, True])
@pytest.mark.parametrize("row_padding", [0, 16])
def test_npy_v1_roundtrip_positive_and_negative_row_pitch_and_nan(
    tmp_path: Path, negative_pitch: bool, row_padding: int
) -> None:
    # Construct known RGBA32F array including a NaN sample
    arr = np.zeros((8, 12, 4), dtype=np.dtype("<f4"))
    for y in range(8):
        for x in range(12):
            arr[y, x] = [x / 11.0, y / 7.0, 0.5, 1.0]
    arr[3, 5, 0] = np.nan

    tex = FakeTexture(
        pixel_format=FakePixelFormat.RGBA32F,
        raw_array=arr,
        negative_pitch=negative_pitch,
        row_padding=row_padding,
    )
    npy_bytes, meta = copy_texture_pixels_to_npy_bytes(tex)
    assert meta["shape"] == [8, 12, 4]
    assert meta["dtype"] == "<f4"

    npy_path = tmp_path / "texture.npy"
    npy_path.write_bytes(npy_bytes)
    loaded = load_validated_npy(npy_path, expected_shape=[8, 12, 4])
    assert loaded.shape == (8, 12, 4)
    assert np.isnan(loaded[3, 5, 0])
    # Exact bit-for-bit equality for all finite elements
    mask = np.isfinite(arr)
    assert np.array_equal(loaded[mask], arr[mask])


def test_npy_loader_rejects_truncated_and_object_arrays(tmp_path: Path) -> None:
    good = encode_npy_v1(bytes(4 * 4 * 2), shape=(4, 4, 1), descr="<u2")
    trunc = tmp_path / "trunc.npy"
    trunc.write_bytes(good[:-4])
    with pytest.raises(BridgeRPCError) as exc:
        load_validated_npy(trunc)
    assert exc.value.code == ErrorCode.PREVIEW_UNAVAILABLE

    obj_path = tmp_path / "obj.npy"
    np.save(obj_path, np.array([{"a": 1}], dtype=object), allow_pickle=True)
    with pytest.raises(BridgeRPCError) as obj_exc:
        load_validated_npy(obj_path)
    assert obj_exc.value.code == ErrorCode.PREVIEW_UNAVAILABLE


def test_texture_analysis_detects_seams_invalid_normals_and_nan() -> None:
    # 1. Seamless periodic grayscale wave -> tiling passes
    h, w = 64, 64
    xs = np.linspace(0, 2 * np.pi, w, endpoint=False, dtype=np.float32)
    ys = np.linspace(0, 2 * np.pi, h, endpoint=False, dtype=np.float32)
    gx, gy = np.meshgrid(xs, ys)
    seamless = ((np.sin(gx) * np.cos(gy) + 1.0) * 0.5)[:, :, np.newaxis].astype("<f4")
    rep_seamless = analyze_npy_array(seamless, checks=["histogram", "tiling", "pbr_range"])
    assert rep_seamless["checks"]["tiling"]["likely_seamless"] is True

    # 2. Hard ramp left->right -> tiling detects X seam
    ramp = np.tile(np.linspace(0.0, 1.0, w, dtype=np.float32), (h, 1))[:, :, np.newaxis].astype("<f4")
    rep_seam = analyze_npy_array(ramp, checks=["tiling"])
    assert rep_seam["checks"]["tiling"]["likely_seamless"] is False

    # 3. Valid flat tangent normal (0.5, 0.5, 1.0) -> normal valid
    flat_n = np.full((32, 32, 3), [0.5, 0.5, 1.0], dtype="<f4")
    rep_n_ok = analyze_npy_array(flat_n, checks=["normal"])
    assert rep_n_ok["checks"]["normal"]["valid"] is True

    # 4. Inverted Z normal (0.5, 0.5, 0.1) + NaN -> normal invalid
    bad_n = np.full((32, 32, 3), [0.5, 0.5, 0.1], dtype="<f4")
    bad_n[0, 0, 0] = np.nan
    rep_n_bad = analyze_npy_array(bad_n, checks=["histogram", "normal"])
    assert rep_n_bad["checks"]["normal"]["valid"] is False
    assert rep_n_bad["checks"]["histogram"]["non_finite"]["nan_count"] == 1


def test_contact_sheet_builds_valid_labeled_grid() -> None:
    tiles = [
        ("baseColor", Image.new("RGBA", (256, 256), (180, 70, 50, 255))),
        ("normal", Image.new("RGBA", (256, 256), (128, 128, 255, 255))),
        ("roughness", Image.new("RGBA", (256, 256), (160, 160, 160, 255))),
        ("height", Image.new("RGBA", (256, 256), (100, 100, 100, 255))),
    ]
    b64, meta = build_contact_sheet_png(tiles, tile_size=192)
    assert len(b64) > 100
    assert meta["grid"] == [2, 2]
    assert len(meta["tiles"]) == 4
