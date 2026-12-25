import base64
import io
import json

import pytest
from PIL import Image

from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from sd_mcp_server.protocol import BridgeRPCError, ErrorCode


@pytest.fixture
def review(tmp_path, monkeypatch):
    server, client = create_server(ServerConfig(state_dir=tmp_path, toolsets={"vision"}))
    calls = []
    flags = {}
    root = tmp_path / "tmp" / "designer"

    def render(method, params, instance_id, timeout_sec):
        if method == "workspace.get_graph_summary":
            return dict(
                instance_id="designer",
                revision="0",
                graph_id="g",
                outputs=[dict(identifier="basecolor", node_id="out")],
                connections=[
                    dict(to_node="out", to_pin="inputNodeOutput", from_node="paint", from_pin="color")
                ],
            )
        assert method in ("preview.render_material", "preview.export_node_texture")
        if method == "preview.export_node_texture":
            assert params["node_id"] == "paint" and params["output_pin"] == "color"
        index = len(calls)
        calls.append((instance_id, params))
        if index == 1 and flags.get("failure"):
            raise BridgeRPCError(ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", "mock failed")
        rel = f"prev_{index:016x}/preview.png"
        path = root / rel
        path.parent.mkdir(parents=True)
        side = params.get("size", 256)
        color = (120, 120, 120, 0 if index == 0 else 255)
        image = Image.new("RGBA", (side, side), color)
        if index == 2:
            image.paste("black", (0, 0, side // 2, side))
        image.save(path)
        return dict(
            instance_id="designer",
            relative_path=rel,
            diffuse_samples=params.get("diffuse_samples",128),
            settings={"diffuse_quality":7},
            environment=flags.get("environment", "studio"),
            graph_id="g",
            revision=str(index if flags.get("stale") else 0),
        )

    monkeypatch.setattr(client, "call", render)

    async def call(**options):
        return await server.call_tool("sd_review_material", {"graph_id": "g", **options})

    try:
        yield call, calls, flags, root
    finally:
        client.close_all()


@pytest.mark.asyncio
async def test_sheet(review):
    call, calls, flags, root = review
    flags["environment"] = "physical_sky"
    result = await call(exposure=1.25, lighting="physical_sky", views=[
        "front", "grazing", "closeup", "tiling", "sphere", "cylinder", "cube", "soft", "rim",
    ])
    assert not result.is_error
    assert [c.type for c in result.content] == ["image", "text"]
    meta = json.loads(result.content[1].text)
    assert meta["tiles"] == [
        "front",
        "grazing",
        "closeup",
        "tiling",
        "sphere",
        "cylinder",
        "cube",
        "soft",
        "rim",
    ]
    assert meta["warnings"][:3] == [
        "front: transparent",
        "grazing: low contrast",
        "closeup: over 20% black or white",
    ]
    assert meta["grid"] == [3, 3]
    with Image.open(io.BytesIO(base64.b64decode(result.content[0].data))) as im:
        assert list(im.size) == meta["canvas_size"] == [816, 900]
    assert [i for i, _ in calls] == [None] + ["designer"] * 8
    assert all(p["exposure"] == 1.25 for _, p in calls if "mesh" in p or "size" in p)
    assert meta["displacement"] == 0.001
    assert all(p["displacement"] == 0.001 for _, p in calls if "size" in p)
    assert calls[1][1]["sun_xy"] == [0.3, 0.45]
    assert calls[5][1]["mesh"] == "cylinder"
    assert calls[7][1]["sun_intensity"] == 0
    assert calls[8][1]["sky_intensity"] == 0.3
    assert meta["cube_source"] == "software_display_maps"
    assert not list(root.iterdir())


@pytest.mark.asyncio
async def test_order_and_validation(review):
    call, calls, _, root = review
    for views in ([], ["front"], ["front", "front"]):
        assert (await call(views=views)).is_error
    assert not calls
    result = await call(views=["sphere", "closeup"], tile_size=512, displacement=0.025)
    assert all(p["displacement"] == 0.025 for _, p in calls)
    assert json.loads(result.content[-1].text)["tiles"] == ["sphere", "closeup"]
    assert calls[0][1]["size"] == 2048 and calls[1][1]["distance"] == 1.3
    assert not list(root.iterdir())


@pytest.mark.parametrize("flag,error", [("stale", "STALE_TARGET"), ("failure", "PREVIEW_UNAVAILABLE")])
@pytest.mark.asyncio
async def test_review_abort(review, flag, error):
    call, calls, flags, root = review
    flags[flag] = True
    result = await call()
    assert result.is_error and json.loads(result.content[0].text)["error_type"] == error
    assert len(calls) == 2 and not list(root.iterdir())


@pytest.mark.asyncio
async def test_cube_first_and_revision_guard(review):
    call, calls, flags, root = review
    result = await call(views=["cube", "rim"])
    assert not result.is_error
    assert calls[0][0] == "designer"
    flags["stale"] = True
    result = await call(views=["cube", "front"])
    assert result.is_error and json.loads(result.content[0].text)["error_type"] == "STALE_TARGET"
    assert not list(root.iterdir())


def test_grayscale_material_map_precision(tmp_path):
    from sd_mcp_server.vision.contact_sheet import load_preview_pil_and_cleanup

    rel = "prev_0000000000000000/preview.png"
    path = tmp_path / "tmp" / "designer" / rel
    path.parent.mkdir(parents=True)
    Image.new("I;16", (4, 4), 32896).save(path)
    im = load_preview_pil_and_cleanup(state_dir=tmp_path, instance_id="designer", relative_path=rel)
    assert im.getpixel((0, 0)) == (128, 128, 128, 255)
    assert not path.exists()


def test_cube_preserves_texture_and_has_three_lit_faces():
    from sd_mcp_server.vision.cube import shade_cube
    from PIL import ImageChops

    uniform = Image.new("RGB", (32, 32), "gray")
    cube = shade_cube({"basecolor": uniform}, 128, 0, 0)
    assert len({cube.getpixel(pos) for pos in [(42, 64), (85, 64), (64, 24)]}) == 3
    uniform.paste("black", (0, 14, 32, 18))
    textured = shade_cube({"basecolor": uniform}, 128, 0, 0)
    assert ImageChops.difference(cube.convert("RGB"), textured.convert("RGB")).getbbox()


@pytest.mark.asyncio
async def test_studio_sheet(review):
    call, calls, _, root = review
    result = await call()
    assert not result.is_error
    meta = json.loads(result.content[-1].text)
    assert meta["tiles"] == ["front", "grazing", "closeup", "tiling", "sphere", "cube",
                             "basecolor", "normal", "roughness"]
    assert meta["renders"]["cube"]["render_size"] == [1024, 1024]
    assert meta["renders"]["cube"]["supersampling"] == 4
    assert meta["display_seam_checks"] == ["basecolor"]
    assert meta["environments"]["basecolor"] == "unlit"
    assert meta["environments"]["front"] == "studio"
    assert "roughness: not connected" in meta["warnings"]
    assert len(calls) == 6  # five native views, one shared basecolor export
    assert all("sun_xy" not in p for _, p in calls)
    assert not list(root.iterdir())


@pytest.mark.asyncio
async def test_legacy_sky_mismatch(review):
    call, _, flags, root = review
    flags["environment"] = "physical_sky"
    result = await call(views=["front", "sphere"])
    assert result.is_error and "0.4.2" in result.content[0].text
    assert not list(root.iterdir())


@pytest.mark.asyncio
async def test_supersampled_sheet(review):
    call, calls, _, root = review
    result = await call(views=["front","sphere"])
    assert not result.is_error
    assert [params["size"] for _,params in calls]==[1024,1024]
    meta = json.loads(result.content[-1].text)
    assert meta["tile_size"]==256 and meta["native_supersampling"]==4
    assert not list(root.iterdir())
    assert all(p["diffuse_samples"]==128 for _,p in calls)
    result=await call(views=["front","sphere"],quality="final")
    assert not result.is_error
    assert [params["size"] for _,params in calls[-2:]]==[1024,1024]
    assert json.loads(result.content[-1].text)["native_supersampling"]==4
    result = await call(views=["front","sphere"], supersampling=2)
    assert not result.is_error
    assert [params["size"] for _,params in calls[-2:]]==[512,512]


def test_resolve_spatial_samples():
    from sd_mcp_server.vision.lookdev import resolve_samples
    image=Image.new("RGBA",(4,4),"black")
    image.putpixel((0,0),(255,255,255,255))
    uv=Image.new("RGBA",(4,4),(127,222,0,0))
    images=resolve_samples({"output":image,"uv":uv},2,2)
    assert images["output"].getpixel((0,0))==(64,64,64,255)
    assert images["uv"].getpixel((0,0))==(127,222,0,0)

@pytest.mark.parametrize("factor", [1, 2, 4])
def test_cube_matches_full_grid_resolve(factor):
    from sd_mcp_server.vision.cube import shade_cube
    maps={"basecolor": Image.linear_gradient("L").convert("RGB")}
    side=128
    reference=shade_cube(maps,side*factor,0,15,supersampling=1)
    expected=reference.convert("RGB").resize((side,side),Image.Resampling.BOX)
    actual=shade_cube(maps,side,0,15,supersampling=factor)
    assert actual.convert("RGB").tobytes()==expected.tobytes()
    if factor==4:
        assert shade_cube(maps,side,0,15).tobytes()==actual.tobytes()


@pytest.mark.asyncio
async def test_cube_matches_sheet_override(review):
    call,_,_,_=review
    result=await call(views=["cube","basecolor"],supersampling=2)
    assert not result.is_error
    cube=json.loads(result.content[-1].text)["renders"]["cube"]
    assert cube["supersampling"]==2 and cube["render_size"]==[512,512]
