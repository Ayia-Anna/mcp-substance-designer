import numpy as np
import pytest

from sd_mcp_server.knowledge import hints
from sd_mcp_server import ServerConfig, create_server
from sd_mcp_server.vision import analyze_npy_array


def test_requiring_two_clean_banks_hides_the_widest_section():
    mask = np.zeros((36, 48), dtype=np.uint16)
    mask[:, 23:25] = 65535
    mask[10:24, 17:31] = 65535
    mask[12:22, 19:29] = 32768
    # Both nominal bank samples can be inside the cavity.
    paired = (mask[:, 20] == 0) & (mask[:, 27] == 0)
    assert np.count_nonzero(mask[paired], axis=1).max() == 2
    audit = hints.texture(analyze_npy_array(mask[:, :, None], checks=["opening"]))
    assert audit["knowledge"]["ids"] == ["diagnostic.opening"]
    low, mid, high = audit["checks"]["opening"]["levels"]
    assert low["square_px"] == mid["square_px"] == 14
    assert mid["origin_xy"] == [17, 10]
    assert high["square_px"] == 2
    assert high["active_pixels"] < mid["active_pixels"]


def test_periodic_corner_is_opt_in():
    mask = np.zeros((13, 19, 1), dtype=np.uint8)
    mask[:6, :6] = 255
    mask = np.roll(mask, (-3, -3), axis=(0, 1))
    checks = analyze_npy_array(mask, checks=["opening", "opening_tiled"])["checks"]
    flat = checks["opening"]["levels"][1]
    repeated = checks["opening_tiled"]["levels"][1]
    assert flat["mask_touches_border"] and not flat["square_wraps"]
    assert (flat["square_px"], flat["tied_origins"]) == (3, 4)
    assert repeated["square_px"] == 6 and repeated["square_wraps"]
    assert repeated["origin_xy"] == [16, 10]


@pytest.mark.parametrize("tiled", [True, False])
def test_largest_square_matches_exhaustive_windows(tiled):
    rng = np.random.default_rng(27)
    key = "opening_tiled" if tiled else "opening"
    for h, w in [(1, 7), (9, 5), (14, 15), (21, 18)]:
        pixels = rng.random((h, w), dtype=np.float32)
        pixels[h // 3:, :w * 2 // 3] = 1
        levels = analyze_npy_array(pixels[:, :, None], checks=[key])["checks"][key]["levels"]
        for item in levels:
            active = pixels > item["above"]
            if active.all() or not active.any():
                assert item["state"] == ("full" if active.all() else "empty")
                continue
            src = np.tile(active, (2, 2)) if tiled else active
            for side in range(min(h, w), 0, -1):
                windows = np.lib.stride_tricks.sliding_window_view(src, (side, side))
                starts = windows[:h, :w].all(axis=(-1, -2))
                if starts.any():
                    assert item["square_px"] == side
                    assert item["tied_origins"] == starts.sum()
                    x, y = item["origin_xy"]
                    assert starts[y, x]
                    break


def test_no_invented_width_for_invalid_empty_or_full_masks():
    mask = np.full((7, 11, 1), 0.5, dtype=np.float32)
    levels = analyze_npy_array(mask, checks=["opening"])["checks"]["opening"]["levels"]
    assert [row["state"] for row in levels] == ["full", "empty", "empty"]
    assert all("square_px" not in row for row in levels)
    for pixels in (np.repeat(mask, 3, axis=2), mask * np.nan, mask - 1, mask + 1):
        audit = hints.texture(analyze_npy_array(pixels, checks=["opening"]))
        assert audit["checks"]["opening"]["skipped"]
        assert "knowledge" not in audit


@pytest.mark.asyncio
async def test_opening_check_uses_the_requested_pin_and_cleans_up(tmp_path, monkeypatch):
    server, client = create_server(ServerConfig(state_dir=tmp_path, toolsets={"vision"}))
    rel = "npy_1234567890abcdef/texture.npy"
    path = tmp_path / "tmp" / "fixture" / rel

    def export(method, params, **kwargs):
        assert method == "preview.export_node_npy"
        assert params["output_pin"] == "gap"
        path.parent.mkdir(parents=True)
        pixels = np.zeros((6, 9, 1), dtype=np.uint16)
        pixels[1:5, 2:6] = 65535
        np.save(path, pixels)
        return {"instance_id": "fixture", "relative_path": rel, "shape": list(pixels.shape)}

    monkeypatch.setattr(client, "call", export)
    try:
        result = await server.call_tool("sd_analyze_texture", {
            "node_id": "mask", "output_pin": "gap", "checks": ["opening", "opening_tiled"],
        })
        assert not result.is_error
        data = result.structured_content
        assert data["knowledge"]["ids"] == ["diagnostic.opening"]
        for key in ("opening", "opening_tiled"):
            middle = data["checks"][key]["levels"][1]
            assert middle["square_px"] == 4 and middle["origin_xy"] == [2, 1]
        assert not path.parent.exists()
    finally:
        client.close_all()
