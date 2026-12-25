"""Plan and execute isolated Designer reviews. Never touches the viewport."""

from collections import Counter
import numpy as np
from PIL import Image, ImageDraw

from ..protocol import BridgeRPCError, ErrorCode
from .contact_sheet import build_contact_sheet_png, load_preview_pil_and_cleanup
from .evidence import check_snapshot, collect


def invalid(message):
    raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", message)


def snapshot_for(client, gid, iid):
    s = client.call(
        "workspace.get_graph_summary",
        dict(graph_id=gid, internal_preflight=True, lookdev=True),
        instance_id=iid,
        timeout_sec=30,
    )
    check_snapshot(
        dict(instance_id=iid or s["instance_id"], graph_id=gid, revision=s["revision"]),
        s,
    )
    return s


def describe(snapshot, controls, lighting, displacement):
    if "lookdev" not in snapshot:
        raise BridgeRPCError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            "UNSUPPORTED_CAPABILITY",
            "Load sd_mcp_bridge 0.5.0+ for LookDev pages.",
        )
    caps = dict(snapshot["lookdev"])
    rows = caps.pop("outputs")
    counts = Counter(r["pin"] for r in rows if r["source"] and r["pin"])
    for key, value in controls.items():
        if key in caps["flags"] and type(value) is bool:
            continue
        if key in caps["binary_enums"] and type(value) is int and value in (0, 1):
            continue
        if key in caps["limits"] and type(value) in (float, int):
            low, high = caps["limits"][key]
            if low <= value <= high:
                continue
        invalid("Unsupported control or value / " + key)
    for active, pin in [
        (controls.get("enable_sss"), "translucency"),
        (controls.get("dielectric_f0_input"), "specularlevel"),
        (controls.get("ambient_occlusion_intensity"), "ambient_occlusion"),
        (controls.get("use_normal"), "normal"),
        (controls.get("use_anisotropy"), "anisotropyLevel"),
        (lighting == "graph", "environment_map"),
    ]:
        if active and not counts[pin]:
            invalid("Missing required input / " + pin)
    disabled = {
        "specularlevel": not controls.get("dielectric_f0_input"),
        "ambientocclusion": not controls.get("ambient_occlusion_intensity"),
        "translucency": not controls.get("enable_sss"),
        "scatteringdistancescale": not controls.get("enable_sss")
        or not counts["translucency"],
        "anisotropylevel": not controls.get("use_anisotropy", True),
        "anisotropyangle": not controls.get("use_anisotropy", True)
        or not counts["anisotropyLevel"],
        "normal": not controls.get("use_normal", True),
        "environmentmap": lighting not in ("auto", "graph"),
        "height": displacement == 0,
    }
    labels = Counter()
    for r in rows:
        key = r["channel"]
        labels[key] += 1
        r["label"] = key if labels[key] == 1 else f"{key}.{labels[key]}"
        r["state"] = (
            "unconnected"
            if not r["source"]
            else "unsupported"
            if not r["pin"]
            else "ambiguous"
            if counts[r["pin"]] > 1
            else "disabled"
            if disabled.get(key)
            else "pending_binding"
        )
    return dict(
        ok=True,
        **{k: snapshot[k] for k in ("instance_id", "graph_id", "revision")},
        channels=rows,
        missing=sorted(set(caps["pins"]) - labels.keys()),
        capabilities=caps,
        controls=controls,
        lighting=lighting,
        displacement=displacement,
        limitations=[
            "Designer PBR Render only",
            "Cube is approximate",
            "Clearcoat scalar only",
            "No thickness, transmission or target engine verification",
            "Capabilities describe bridge mappings. Actual bindings require a render.",
        ],
    )


def bindings(report, records):
    if not report:
        return
    for row in report["channels"]:
        if row["state"] == "pending_binding" and any(
            row["pin"] in (r.get("channels") or []) for r in records
        ):
            row["state"] = "bound_unverified"


def pages_for(report):
    rows = report["channels"]
    connected = [r for r in rows if r["source"]]
    inputs = {r["channel"]: r for r in connected if r["pin"]}
    pages, skipped = {}, {}
    for i in range(0, len(connected), 9):
        pages["channels" if i == 0 else f"channels_{i // 9 + 1}"] = [
            r["label"] for r in connected[i : i + 9]
        ]
    if not inputs.keys() - {"environmentmap"} or any(
        r["state"] == "ambiguous" for r in rows
    ):
        skipped["native"] = "No bindable material or duplicate pins"
    else:
        advanced = inputs.keys() & {
            "anisotropylevel",
            "specularlevel",
            "translucency",
            "scatteringdistancescale",
            "opacity",
            "emissive",
        }
        cube = bool(
            inputs.keys()
            & {"basecolor", "roughness", "metallic", "normal", "ambientocclusion"}
        )
        geometry = (
            "cylinder"
            if advanced or not cube or report["controls"].get("enable_clearcoat")
            else "cube"
        )
        source = next(
            (
                k
                for k in (
                    "basecolor",
                    "normal",
                    "roughness",
                    "metallic",
                    "height",
                    "ambientocclusion",
                )
                if k in inputs
            ),
            None,
        )
        pages = {
            "quick": ["front", "grazing", "sphere", source or "cylinder"],
            "overview": [
                "front",
                "grazing",
                "closeup",
                "tiling",
                "sphere",
                geometry,
                "basecolor",
                "normal",
                "roughness",
            ],
            "diagnostics": list(report["capabilities"]["passes"]),
            **pages,
        }
        for page, key in {
            "metallic": "metallic",
            "anisotropy": "anisotropylevel",
            "sss": "translucency",
            "ao": "ambientocclusion",
            "specular": "specularlevel",
            "height": "height",
            "normal": "normal",
        }.items():
            row = inputs.get(key)
            stats = (row or {}).get("stats", {})
            if not row:
                skipped[page] = "Missing bindable " + key
            elif (
                key in ("metallic", "anisotropylevel", "translucency")
                and stats.get("max", 1) <= 0
            ):
                skipped[page] = "Zero " + key
            elif key == "height" and not report["displacement"]:
                skipped[page] = "Zero displacement"
            else:
                pages[page] = [job[0] for job in jobs(page, report)]
        if (
            "clearcoat_weight" in report["controls"]
            and report["controls"]["clearcoat_weight"] > 0
        ):
            pages["clearcoat"] = ["off", "on"]
        else:
            skipped["clearcoat"] = "Provide positive clearcoat_weight for scalar test"
    if "metallic" in pages:
        pages["metallic"] = [
            f"{title} {pin}"
            for title, _, _, passes, _ in jobs("metallic", report)
            for pin in passes
        ]
    for row in connected:
        if "stats" in row:
            row["signal"] = (
                "invalid"
                if row["stats"]["nonfinite"]
                else "constant"
                if row["stats"]["constant"]
                else "varying"
            )
        else:
            row["signal"] = "untested"
    report["skipped"] = skipped
    report["pages"] = {}
    for name, tiles in pages.items():
        if name.startswith("channels"):
            cost = 0
        elif name in ("overview", "quick"):
            cost = sum(
                t in ("front", "grazing", "sphere", "cylinder", "closeup", "tiling")
                for t in tiles
            )
        else:
            cost = len(jobs(name, report))
        report["pages"][name] = dict(tiles=tiles, native_computes_cold=cost)
    report["warnings"] = [
        f"{r['label']} / {r['state']} / {r['reason'] or 'duplicate pin'}"
        for r in rows
        if r["state"] in ("unsupported", "ambiguous")
    ]
    if report["controls"].get("enable_clearcoat") is False and report["controls"].get(
        "clearcoat_weight"
    ):
        report["warnings"].append("Clearcoat disabled outside scalar comparison")
    report["unverified"] = [
        r["label"]
        for r in connected
        if r["signal"] == "untested" or r["state"] == "disabled"
    ]
    report["native_computes_cold"] = sum(
        item["native_computes_cold"] for item in report["pages"].values()
    )
    return report


def jobs(page, report):
    # label, camera/light preset, switches, passes, relative environment rotation
    if page == "diagnostics":
        return [("sphere", "sphere", {}, report["capabilities"]["passes"], 0)]
    if page == "metallic":
        return [
            (str(rot), "sphere", {}, ["output", "raw_specular"], rot)
            for rot in (0, 90, 180)
        ]
    key, off, on = {
        "sss": ("enable_sss", False, True),
        "clearcoat": ("enable_clearcoat", False, True),
        "anisotropy": ("use_anisotropy", False, True),
        "ao": (
            "ambient_occlusion_intensity",
            0,
            report["controls"].get("ambient_occlusion_intensity") or 1,
        ),
        "specular": ("dielectric_f0_input", 0, 1),
        "normal": ("use_normal", False, True),
        "height": ("displacement", 0, report["displacement"]),
    }[page]
    setups = {
        "sss": [("sphere", 0), ("rim", 0)],
        "anisotropy": [("cylinder", 0), ("cylinder", 90)],
        "height": [("grazing", 0)],
        "normal": [("grazing", 0)],
        "ao": [("front", 0)],
    }.get(page, [("sphere", 0)])
    result = []
    for preset, rotation in setups:
        for label, value in (("off", off), ("on", on)):
            title = f"{preset} {rotation} {label}" if len(setups) > 1 else label
            result.append((title, preset, {key: value}, ["output"], rotation))
    return result


def verify_samples(info, expected):
    if (
        info.get("diffuse_samples") != expected
        or info.get("settings", {}).get("diffuse_quality") != expected.bit_length() - 1
    ):
        raise BridgeRPCError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            "UNSUPPORTED_CAPABILITY",
            "Diffuse sampling not confirmed. Load sd_mcp_bridge 0.5.3+.",
        )


def resolve_samples(images, size, factor):
    """Average the native display PNG with premultiplied alpha; never mix UV seams or encoded vectors."""
    expected = (size * factor,) * 2
    for name, image in images.items():
        if image.size != expected:
            raise ValueError("Unexpected supersampled dimensions")
        if factor > 1:
            method = (
                Image.Resampling.BOX if name == "output" else Image.Resampling.NEAREST
            )
            images[name] = image.resize((size, size), method)
    return images


def consume(info, state, iid, passes, size):
    paths = info.pop("pass_paths", {})
    if "relative_path" in info:
        paths["legacy"] = info.pop("relative_path")
    images = {}
    failure = None
    for name, path in paths.items():
        try:
            image = load_preview_pil_and_cleanup(
                state_dir=state, instance_id=iid, relative_path=path
            )
            if image.size != (size, size):
                raise ValueError("Unexpected render dimensions")
            images[name] = image
        except (BridgeRPCError, OSError, ValueError) as exc:
            failure = exc
    if failure:
        raise failure
    if set(images) != set(passes):
        raise ValueError("Missing native passes. Load sd_mcp_bridge 0.5.0+.")
    return images


def coverage(image, uv=None):
    # Native PBR Render clears UV to black outside geometry. Ignore data alpha.
    if uv is not None and uv.size == image.size:
        mask = np.any(np.asarray(uv)[..., :2] != 0, axis=2)
        if mask.any():
            return mask, "native_uv"
    return subject(image), "estimated"


def subject(image):
    # Exclude flat studio borders. A central crop avoids perimeter sky on non-uniform backgrounds.
    a = np.asarray(image)
    h, w = a.shape[:2]
    mask = np.zeros((h, w), bool)
    mask[h // 6 : -h // 6, w // 6 : -w // 6] = True
    corners = a[[0, 0, -1, -1], [0, -1, 0, -1], :3]
    if (corners == corners[0]).all():
        # Flood only connected borders. Interior pixels may match the backdrop.
        matte = Image.fromarray(
            np.any(a[..., :3] != corners[0], axis=2).astype("uint8")
        ).copy()
        for point in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]:
            ImageDraw.floodfill(matte, point, 2)
        fg = np.asarray(matte) != 2
        if (
            fg.any()
            and (fg[0].mean() + fg[-1].mean() + fg[:, 0].mean() + fg[:, -1].mean())
            < 3.95
        ):
            mask = fg
    return mask


def metrics(image, mask, output="output"):
    pixels = np.asarray(image)[mask]
    result = dict(
        samples=len(pixels), alpha_range=list(image.getchannel("A").getextrema())
    )
    if output == "output":
        pixels = pixels[pixels[:, 3] > 0]
    if not len(pixels):
        return dict(result, warning="transparent")
    y = pixels[:, :3] @ [0.299, 0.587, 0.114]
    result.update(mean_255=float(y.mean()), p95_255=float(np.percentile(y, 95)))
    if output == "output":
        clip = float(np.mean((y < 0.5) | (y > 254.5)))
        result["clip_fraction"] = clip
        if y.std() < 2:
            result["warning"] = "low contrast"
        elif clip > 0.2:
            result["warning"] = "over 20% black or white"
    return result


def special(
    client, state, snapshot, report, page, base, presets, check_light, factor=1
):
    tiles, records, differences = [], [], []
    iid = snapshot["instance_id"]
    if page.startswith("channels"):
        labels = report["pages"][page]["tiles"]
        rows = [r for r in report["channels"] if r["label"] in labels]
        report["regions"], images = collect(client, state, snapshot, rows, labels)
        pages_for(report)
        for label in labels:
            if label not in images:
                tile = Image.new("RGBA", (base["size"],) * 2, "#292931")
                ImageDraw.Draw(tile).text((12, 12), "No numeric evidence", fill="white")
                images[label] = tile
            tiles.append((label, images[label]))
        report["display"] = (
            "Raw normalized values clipped to 0..1, RGB without alpha compositing"
        )
    else:
        for title, preset, override, passes, rotation in jobs(page, report):
            requested = list(dict.fromkeys([*passes, "uv"]))
            params = dict(base, **presets[preset], preset=preset, passes=requested)
            params["size"] *= factor
            if params["lighting"] != "physical_sky":
                for k in ("sun_xy", "sky_intensity", "sun_intensity"):
                    params.pop(k, None)
            if (
                page == "sss"
                and preset == "rim"
                and (
                    base["lighting"] == "graph"
                    or (
                        base["lighting"] == "auto"
                        and any(
                            r["pin"] == "environment_map" and r["source"]
                            for r in report["channels"]
                        )
                    )
                )
            ):
                rotation = 180
                title = title.replace("rim 0", "env 180")
            params["environment_rotation"] = (
                base["environment_rotation"] + rotation
            ) % 360
            params["displacement"] = override.pop("displacement", base["displacement"])
            params["controls"] = {**base["controls"], **override}
            info = client.call(
                "preview.render_material",
                params,
                instance_id=iid,
                timeout_sec=params["timeout_ms"] / 1000 + 5,
            )
            images = consume(info, state, iid, requested, params["size"])
            resolve_samples(images, base["size"], factor)
            info["supersampling"] = factor
            check_snapshot(snapshot, info)
            check_light(info, params["lighting"])
            verify_samples(info, params["diffuse_samples"])
            if info.get("controls") != params["controls"]:
                raise ValueError("Material controls not confirmed")
            mask, info["mask_source"] = coverage(images["output"], images["uv"])
            info["metrics"] = {}
            for name in passes:
                image = images[name]
                label = (
                    name
                    if page == "diagnostics"
                    else f"{title} {name}"
                    if len(passes) > 1
                    else title
                )
                info["metrics"][name] = metrics(image, mask, name)
                if name != "output":
                    image = image.copy()
                    image.putalpha(255)
                tiles.append((label, image))
            records.append(dict(label=title, **info))
            if title.endswith("on"):
                a, b = (np.asarray(t[1], dtype=float) for t in tiles[-2:])
                delta = np.abs(a - b)[mask, :3].mean(axis=1)
                differences.append(
                    dict(
                        pair=[tiles[-2][0], title],
                        mean_255=float(delta.mean()),
                        p95_255=float(np.percentile(delta, 95)),
                        changed_fraction=float((delta > 0).mean()),
                        observation="response_observed"
                        if delta.any()
                        else "no_display_difference",
                    )
                )
    bindings(report, records)
    if differences:
        key = {
            "sss": "translucency",
            "ao": "ambientocclusion",
            "specular": "specularlevel",
            "anisotropy": "anisotropylevel",
            "normal": "normal",
            "height": "height",
        }.get(page)
        for row in report["channels"]:
            if row["channel"] == key and row["pin"] and row["source"]:
                row["comparison"] = (
                    "response_observed"
                    if any(d["changed_fraction"] for d in differences)
                    else "no_display_difference"
                )
    png, meta = build_contact_sheet_png(tiles, tile_size=base["size"])
    return png, dict(
        report,
        **meta,
        page=page,
        renders=records,
        comparisons=differences,
        comparison_scope="Display RGB only. Noise may cause differences. No pass/fail inference.",
    )
