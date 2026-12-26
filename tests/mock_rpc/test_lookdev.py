import json
import numpy as np
import pytest
from PIL import Image
from sd_mcp_bridge.handlers import material
from sd_mcp_bridge.protocol import BridgeRPCError
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server
from sd_mcp_server.vision.evidence import measure, regions
from sd_mcp_server.vision.lookdev import subject


def test_semantics():
    a = np.zeros((12, 12, 1), np.float32)
    a[4, 4] = 1
    assert measure(a, "metallic")["coverage"]["high"] == 1 / 144
    samples = dict(metallic=a, basecolor=np.zeros((12, 12, 3)))
    assert regions(samples, "srgb")["metal"]["warnings"]
    assert not regions(samples, "")["metal"]["warnings"]
    a[2, 2] = np.nan
    assert measure(a, "opacity")["nonfinite"] == 1
    image = Image.new("RGBA", (20, 20), "black")
    image.paste("white", (4, 4, 16, 16))
    image.putpixel((8, 8), (0, 0, 0, 255))
    assert subject(image).sum() == 144


def test_controls_and_inventory():
    links = {"anisotropyLevel": 1, "anisotropyAngle": 2}
    material.apply_controls({"use_anisotropy": False}, links, {})
    assert not links
    for controls in (
        {"enable_sss": True},
        {"enable_clearcoat": 1},
        {"dielectric_f0": 0.09},
        {"shape": 1},
    ):
        with pytest.raises(BridgeRPCError):
            material.apply_controls(controls, {}, {})
    rows = material.inventory(
        [
            dict(
                node_id="a",
                identifier="packed",
                usages=[
                    dict(name="roughness", components="G"),
                    dict(name="metallic", components="B"),
                ],
            )
        ],
        [],
    )["outputs"]
    assert [r["components"] for r in rows] == ["G", "B"]
    assert all(not r["pin"] for r in rows)
    assert material.sources(
        [("a", "sbs::compositing::output", dict(identifier="anisotropyAngle"))],
        [("n", "p", "a", "inputNodeOutput")],
    ) == {"anisotropyAngle": ("n", "p")}


@pytest.mark.asyncio
async def test_lookdev_pages(tmp_path, monkeypatch):
    server, client = create_server(
        ServerConfig(state_dir=tmp_path, toolsets={"vision"})
    )
    root = tmp_path / "tmp" / "host"
    renders = []
    keys = [
        "metallic",
        "anisotropyLevel",
        "anisotropyAngle",
        "translucency",
        "clearcoat",
        "ambientOcclusion",
        "specularLevel",
        "height",
        "normal",
        "other",
        "sheen",
    ]
    outputs = [dict(node_id=k, identifier=k) for k in keys]
    edges = [
        dict(to_node=k, to_pin="inputNodeOutput", from_node=k + "src", from_pin="p")
        for k in keys
    ]
    header = dict(instance_id="host", revision="v1", graph_id="g")
    metal = 0
    stale = False

    def call(method, params, instance_id, timeout_sec):
        if method == "workspace.get_graph_summary":
            return dict(
                header,
                lookdev=material.inventory(outputs, edges),
                outputs=outputs,
                connections=edges,
            )
        if method == "preview.export_node_npy":
            rel = "npy_0000000000000000/texture.npy"
            path = root / rel
            path.parent.mkdir(parents=True)
            value = metal if params["node_id"] == "metallicsrc" else 0.7
            np.save(path, np.full((8, 8, 1), value, dtype=np.float32))
            return dict(header, relative_path=rel, channel_order=["L"], shape=[8, 8, 1])
        assert method == "preview.render_material"
        renders.append(params)
        paths = {}
        for i, name in enumerate(params["passes"]):
            rel = f"prev_{i:016x}/preview.png"
            paths[name] = rel
            path = root / rel
            path.parent.mkdir(parents=True)
            Image.new(
                "RGBA",
                (params["size"],) * 2,
                (len(renders), 0, 0, 255 if i == 0 else 0),
            ).save(path)
        info = dict(
            header,
            environment="studio",
            controls=params["controls"],
            diffuse_samples=128,
            settings={"diffuse_quality": 7},
            pass_paths=paths,
            channels=keys,
        )
        if stale:
            info["revision"] = "v2"
        return info

    monkeypatch.setattr(client, "call", call)

    async def run(page=None, **kwargs):
        opts = dict(graph_id="g", controls={"clearcoat_weight": 0.6}, **kwargs)
        if page:
            opts["page"] = page
        result = await server.call_tool(
            "sd_review_material" if page else "sd_plan_material_review", opts
        )
        assert not result.is_error, result.content[-1].text
        assert not list(root.iterdir())
        return json.loads(result.content[-1].text)

    try:
        plan = await run()
        assert "diagnostic.metal" not in plan["knowledge"]["ids"]
        intended = await run(expected_effects=["metallic"])
        assert intended["knowledge"]["reasons"]["diagnostic.metal"] == "zero_signal"
        quick = await run(profile="quick", expected_effects=["metallic"])
        assert quick["knowledge"]["reasons"]["diagnostic.metal"] == "unmeasured"
        assert (
            not renders
            and "metallic" in plan["skipped"]
            and "channels_2" in plan["pages"]
        )
        assert plan["channels"][0]["signal"] == "constant"
        assert plan["channels"][4]["state"] == "unsupported"
        assert plan["channels"][3]["state"] == "disabled"
        metal = 1
        assert "metallic" in (await run())["pages"]
        assert len((await run("diagnostics"))["tiles"]) == 6 and len(renders) == 1
        assert len((await run("channels_2"))["tiles"]) == 2
        assert len((await run("metallic"))["tiles"]) == 6
        for name in (
            "anisotropy",
            "sss",
            "ao",
            "clearcoat",
            "specular",
            "height",
            "normal",
        ):
            data = await run(name)
            assert data["comparisons"][0]["observation"] == "response_observed"
            assert renders[-1].get("camera_xy") == renders[-2].get("camera_xy")
            assert (
                renders[-1]["environment_rotation"]
                == renders[-2]["environment_rotation"]
            )
        stale = True
        result = await server.call_tool(
            "sd_review_material", dict(graph_id="g", page="diagnostics")
        )
        assert result.is_error and "STALE_TARGET" in result.content[-1].text
        assert not list(root.iterdir())
    finally:
        client.close_all()


def test_uv_coverage_gradient():
    from sd_mcp_server.vision.lookdev import coverage, metrics

    y, x = np.mgrid[:256, :256]
    inside = (x - 128) ** 2 + (y - 128) ** 2 < 97**2
    rgb = np.repeat((x // 4 + 20)[..., None], 3, axis=2).astype("uint8")
    rgb[inside] = 42
    uv = np.zeros_like(rgb)
    uv[inside, 1] = 128
    image = Image.fromarray(rgb).convert("RGBA")
    mask, source = coverage(image, Image.fromarray(uv))
    assert source == "native_uv" and np.array_equal(mask, inside)
    assert abs(metrics(image, mask)["mean_255"] - 42) < 1e-5
    assert coverage(image, Image.new("RGB", image.size))[1] == "estimated"


def test_procedural_dependencies(tmp_path):
    pkg = tmp_path / "wall.sbs"
    pkg.write_text(
        '<package><fileUID v="a"/><dependencies><dependency><filename v="sbs://lib.sbs"/></dependency></dependencies><content><graph/></content></package>'
    )
    lib = tmp_path / "lib.sbs"
    lib.write_text(
        '<package><content><resource><filepath v="sbs://resources/a.png"/></resource></content></package>'
    )
    (tmp_path / "resources").mkdir()
    bitmap = tmp_path / "resources/a.png"
    bitmap.write_bytes(b"original")

    def key(rev=1):
        return material.procedural_key(
            pkg, tmp_path, [], {"basecolor": ["42", "output"]}, [rev]
        )

    first = key()
    assert first and key(2) != first
    pkg.write_text(pkg.read_text().replace('v="a"', 'v="b"'))
    assert key() == first
    bitmap.write_bytes(b"modified")
    assert key() != first
    lib.write_text("<package><content><graph/></content></package>")
    assert key() != first
    pkg.write_text(pkg.read_text().replace("sbs://lib.sbs", "other.sbs"))
    assert key() is None


def test_home_button_scope():
    from types import SimpleNamespace
    from sd_mcp_bridge.handlers.home import home_screen

    clicked = []

    def button(text, checkable=False):
        return SimpleNamespace(
            text=lambda: text,
            isCheckable=lambda: checkable,
            isVisible=lambda: text not in clicked,
            isEnabled=lambda: True,
            click=lambda: clicked.append(text),
        )

    buttons = [button("Do not show on startup", True), button("Close")]
    main = SimpleNamespace(findChildren=lambda _: [])
    widgets = SimpleNamespace(
        QAbstractButton=object,
        QApplication=SimpleNamespace(
            activeModalWidget=lambda: None, allWidgets=lambda: buttons
        ),
    )
    assert home_screen(main, widgets)["status"] == "not_detected"
    buttons.extend([button("Close home screen"), button("Close home screen")])
    assert home_screen(main, widgets)["status"] == "ambiguous"
    buttons.pop()
    assert home_screen(main, widgets, True)["status"] == "visible"
    assert not clicked
    assert home_screen(main, widgets) == dict(status="closed", clicked=True)
    assert home_screen(main, widgets)["status"] == "not_detected"
    assert clicked == ["Close home screen"]
    widgets.QApplication.translate = lambda context, text: "Startseite schließen" if context=="AlgHomeScreen" else text
    for label in ("关闭主屏幕","ホーム画面を閉じる","Startseite schließen"):
        buttons.append(button(label))
        assert home_screen(main,widgets) == dict(status="closed",clicked=True)
        assert clicked[-1] == label
    widgets.QApplication.activeModalWidget = lambda: object()
    assert home_screen(main, widgets)["status"] == "modal_blocked"
