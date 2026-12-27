"""Expand a preset to ordinary sd_build_graph_batch arguments. Never contact Designer."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from ..recipes.compose import compose_recipes
from ..recipes.library import prepare_recipe
from .hints import attach
from .index import COAT_CHANNELS, index


class Surface:
    """Build a typed subgraph using Designer pin names and graph-space RGB."""

    def __init__(self, dsl: dict):
        self.dsl = dsl

    def node(self, name: str, kind: str, inputs: dict | None = None, **params) -> str:
        self.dsl["nodes"].append(
            {"ref": name, "type": "sbs::compositing::" + kind, "params": params}
        )
        for pin, source in (inputs or {}).items():
            self.dsl["connections"].append({"from": source, "to": name + "." + pin})
        return name + ".unique_filter_output"

    def constant(self, name: str, value: list[float] | float) -> str:
        rgb = isinstance(value, list)
        color = value if rgb else [value] * 3
        return self.node(name, "uniform", colorswitch=rgb, outputcolor=[*color, 1.0])

    def remap(
        self, name: str, source: str, low: float, high: float, in_low=0.0, in_high=1.0
    ) -> str:
        return self.node(
            name,
            "levels",
            {"input1": source},
            leveloutlow=low,
            levelouthigh=high,
            levelinlow=in_low,
            levelinhigh=in_high,
        )

    def blend(
        self,
        name: str,
        background: str,
        foreground: str,
        mask: str | None = None,
        strength=1.0,
        mode=0,
    ) -> str:
        inputs = {"destination": background, "source": foreground}
        if mask:
            inputs["opacity"] = mask
        return self.node(name, "blend", inputs, blendingmode=mode, opacitymult=strength)

    def substrate(
        self, pins: dict, palette: dict, color: list[float], defaults: dict
    ) -> dict:
        """Use authored color drivers only. Height may include lighting-like slopes."""
        paint = self.constant("tint", color)
        for port, factors in palette["variation"].items():
            driver = pins.get("body." + port)
            if driver:
                shade = self.constant(
                    "shade", [x * y for x, y in zip(color, factors, strict=True)]
                )
                paint = self.blend("base_tint", shade, paint, driver)
                break
        rough = pins.get("body.roughness") or self.remap(
            "base_roughness", pins["body.height"], *defaults["roughness"]
        )
        for port, filler in palette["grout"].items():
            mask = pins.get("body." + port)
            if mask:
                paint = self.blend(
                    "masonry_color",
                    self.constant("grout_color", filler["color"]),
                    paint,
                    mask,
                )
                rough = self.blend(
                    "masonry_finish",
                    self.constant("grout_roughness", filler["roughness"]),
                    rough,
                    mask,
                )
                break
        return {
            "basecolor": paint,
            "roughness": rough,
            "height": pins["body.height"],
            "metallic": self.constant("base_metal", defaults["metallic"]),
        }

    def signals(self, operations: list[dict], pins: dict) -> dict:
        """Evaluate the validated, ordered mask transformations."""
        for op in operations:
            name = op["name"]
            source = pins[op["source"]]
            if "blur" in op:
                source = self.node(
                    "smooth_" + name, "blur", {"input1": source}, intensity=op["blur"]
                )
            if "warp" in op:
                warp = op["warp"]
                source = self.node(
                    "warp_" + name,
                    "directionalwarp",
                    {"input1": source, "inputintensity": pins[warp["guide"]]},
                    intensity=warp["intensity"],
                    warpangle=warp["angle"],
                )
            if "multiply" in op:
                source = self.blend(
                    "modulate_" + name, source, pins[op["multiply"]], mode=3
                )
            if "range" in op:
                low, high, a, b = op["range"]
                source = self.remap("ramp_" + name, source, a, b, low, high)
            if "add" in op:
                # Remap the local relief before adding its supporting surface.
                source = self.blend("add_" + name, pins[op["add"]], source, mode=1)
            pins[name] = source
        return {op["name"]: pins[op["name"]] for op in operations}

    def cover(
        self, outputs: dict, pins: dict, masks: dict, coats: list[dict], strength: float
    ) -> dict:
        requirements = defaultdict(list)
        for i, coat in enumerate(coats):
            name = coat["mask"]
            mask = masks[name]
            for key, value in coat.items():
                if key == "mask":
                    continue
                mode = 0
                weight = strength
                channel = "basecolor" if key == "darken" else key
                prefix = f"coat_{i}_{channel}"
                if channel in COAT_CHANNELS and channel not in outputs:
                    # Keep uncoated pixels black, including when strength is zero.
                    zero = [0.0] * 3 if channel == "emissive" else 0.0
                    outputs[channel] = self.constant("base_" + channel, zero)
                if key == "height":
                    foreground = pins[value["source"]]
                    weight *= abs(value["depth"])
                    if value.get("mode") != "replace":
                        mode = 2 if value["depth"] < 0 else 1
                    requirements[name].append("normal")
                else:
                    if key == "darken":
                        value = [value] * 3
                        mode = (
                            3  # Multiply preserves substrate variation in wet regions.
                        )
                    foreground = self.constant(prefix + "_value", value)
                outputs[channel] = self.blend(
                    prefix, outputs[channel], foreground, mask, weight, mode
                )
                requirements[name].append(channel)
        return dict(requirements)

    def ambient_occlusion(self, height: str) -> str:
        """Reuse the calibrated HBAO from the hub without adding unused curvature nodes."""
        hub = prepare_recipe("pbr_height_to_ao_curvature", {})
        ref, output = hub["outputs"]["ao"].split(".")
        nodes = hub["batch_dsl"]["nodes"]
        source = next(n for n in nodes if n["ref"] == ref)
        self.dsl["nodes"].append({**source, "ref": "surface_ao"})
        self.dsl["connections"].append({"from": height, "to": "surface_ao.input"})
        return "surface_ao." + output


def _channel(name: str) -> str:
    value = name.replace("_", "").casefold()
    return "ambientocclusion" if value == "ao" else value


def _output_usage(row: dict) -> str | None:
    """Read both the PBR template and sd_get_graph_summary output formats."""
    usages = row.get("usages") or []
    if not isinstance(usages, list) or len(usages) > 1:
        raise ValueError(
            "Use a separate Output for each channel, not a packed texture."
        )
    usage = usages[0] if usages else row
    if isinstance(usage, dict):
        if str(usage.get("components") or "RGBA").upper() not in ("RGBA", "RGB", "L"):
            raise ValueError("Cannot bind an individual component of a packed Output.")
        usage = usage.get("name") if usages else row.get("usage")
    return usage or row.get("identifier")


def _targets(raw: dict[str, str] | list[dict] | None) -> dict[str, str]:
    pairs = (
        ((_output_usage(r), r.get("node_id")) for r in raw)
        if isinstance(raw, list)
        else (raw or {}).items()
    )
    targets = {}
    for key, node in pairs:
        if (
            not isinstance(key, str)
            or not isinstance(node, str)
            or _channel(key) in targets
        ):
            raise ValueError("Provide each Output usage and node_id exactly once.")
        targets[_channel(key)] = node
    return targets


def _encode_srgb(value: float) -> float:
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def reachable(dsl, endpoint):
    incoming = defaultdict(list)
    for edge in dsl["connections"]:
        incoming[edge["to"].split(".")[0]].append(edge["from"])
    todo = [endpoint]
    seen = set()
    while todo:
        pin = todo.pop()
        if pin not in seen:
            seen.add(pin)
            todo.extend(incoming[pin.split(".")[0]])
    return seen


def plan_material(
    id: str,
    base: str | None = None,
    overrides: dict[str, dict] | None = None,
    strength: float = 1.0,
    color: list[float] | None = None,
    normal_y: str = "directx",
    output_nodes: dict[str, str] | list[dict] | None = None,
    required_channels: list[str] | None = None,
    detail: str = "full",
    color_space: str = "raw",
    *,
    library=None,
) -> dict[str, Any]:
    kb = library or index()
    item = kb.rows.get(id, {})
    if item.get("kind") not in ("material", "assembly"):
        raise ValueError("Use a material or assembly ID from sd_search_knowledge.")
    assembly = kb.rows[item.get("assembly", id)]
    defaults = assembly["defaults"]
    body = base if base is not None else item.get("base", assembly["bases"][0])
    if body not in assembly["bases"]:
        raise ValueError(f"Choose a compatible base from {assembly['bases']}")
    if (
        type(strength) not in (float, int)
        or not 0 <= strength <= 1
        or normal_y not in ("directx", "opengl")
    ):
        raise ValueError("Use strength in [0,1] and normal_y directx or opengl.")
    if detail not in ("summary", "full"):
        raise ValueError("Use detail summary or full.")
    if color_space not in ("raw", "srgb", "linear"):
        raise ValueError(
            "Use raw graph values, srgb or linear RGB for the sRGB output template."
        )
    custom_color = color is not None
    if color is None:
        color = list(item.get("color", defaults["color"]))
        color_space = "raw"
    if (
        not isinstance(color, list)
        or len(color) != 3
        or any(type(x) not in (int, float) or not 0 <= x <= 1 for x in color)
    ):
        raise ValueError("Use three RGB values in [0,1].")
    graph_color = [_encode_srgb(x) for x in color] if color_space == "linear" else color
    aliases = {"body": body, **assembly["layers"]}
    overrides = overrides or {}
    if overrides.keys() - aliases.keys() or any(
        not isinstance(v, dict) for v in overrides.values()
    ):
        raise ValueError(f"Key recipe overrides by {list(aliases)}.")
    links = assembly["wiring"]
    # A preset can specialize a shared recipe. Keep caller overrides local and
    # never transfer substrate-specific controls to a different recipe.
    effective = {
        alias: {**values, **overrides.get(alias, {})}
        for alias, values in item.get("overrides", {}).items()
        if alias != "body" or body == item.get("base")
    }
    effective = {**overrides, **effective}
    if assembly["layers"]:
        parts = [
            {"recipe_id": rid, "alias": k, "overrides": effective.get(k, {})}
            for k, rid in aliases.items()
        ]
        built = compose_recipes(parts, links, False)
        dsl, pins = built["batch_dsl"], built["outputs"]
    else:
        recipe = prepare_recipe(body, effective.get("body", {}))
        dsl = recipe["batch_dsl"]
        pins = {"body." + k: v for k, v in recipe["outputs"].items()}
    dsl.update(frame={"title": item["title"]}, undo_label="MCP: " + id)
    graph = Surface(dsl)
    outputs = graph.substrate(pins, kb.rows["technique.palette"], graph_color, defaults)
    masks = graph.signals(assembly["signals"], pins)
    # Clip opacity once. A height profile may reference the same raw signal
    # as the coat mask, so overwriting pins would square the face coverage.
    face = assembly.get("face_masks", {}).get(body)
    if face:
        for name in dict.fromkeys(coat["mask"] for coat in assembly["coats"]):
            masks[name] = graph.blend(
                "clip_" + name, masks[name], pins["body." + face], mode=3
            )
    required = graph.cover(outputs, pins, masks, assembly["coats"], strength)
    is_metal = bool(defaults["metallic"]) or any(
        "metallic" in c for c in assembly["coats"]
    )
    targets = _targets(output_nodes)
    requested = {_channel(channel) for channel in required_channels or ()}
    if "ambientocclusion" in targets.keys() | requested:
        outputs["ambientocclusion"] = graph.ambient_occlusion(outputs["height"])
    outputs["normal"] = graph.node(
        "surface_normal",
        "normal",
        {"input1": outputs["height"]},
        intensity=defaults["normal"],
        inversedy=normal_y == "opengl",
    )
    # Standalone recipes can expose a preview normal. Only drop a dedicated
    # leaf when no layer consumes it. Bevel and other multi-output nodes stay.
    preview = pins.get("body.normal")
    if preview and preview not in masks.values() and not any(
        edge["from"] == preview for edge in dsl["connections"]
    ):
        ref = preview.split(".", 1)[0]
        if any(
            n["ref"] == ref and n["type"] == "sbs::compositing::normal"
            for n in dsl["nodes"]
        ):
            dsl["nodes"] = [n for n in dsl["nodes"] if n["ref"] != ref]
            dsl["connections"] = [
                e for e in dsl["connections"] if not e["to"].startswith(ref + ".")
            ]
    for mask, channels in required.items():
        for channel in channels:
            if masks[mask] not in reachable(dsl, outputs[channel]):
                raise ValueError(f"Detached {mask} -> {channel}")
    if (
        targets.keys() - outputs.keys()
        or len(set(targets.values())) != len(targets)
        or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", v) for v in targets.values())
    ):
        raise ValueError(
            "Use distinct existing output node IDs keyed by supported channels."
        )
    for key, node in targets.items():
        dsl["connections"].append(
            {"from": outputs[key], "to": f"existing:{node}.inputNodeOutput"}
        )
    gaps = sorted(requested - outputs.keys())
    pending = sorted(outputs.keys() - targets.keys())
    report = {
        "id": id,
        "assembly": assembly["id"],
        "parts": aliases,
        "links": dict(links),
        "outputs": outputs,
        "masks": masks,
        "mask_targets": required,
        "unbound": pending,
        "unsupported": gaps,
        "status": "unsupported"
        if gaps
        else "needs_wiring"
        if pending
        else "ready_for_preflight",
        "steps": [assembly["method"], assembly["check"]],
        "dry_run": True,
        "offline": True,
        "controls": {
            "color": color,
            "color_space": color_space,
            "graph_rgb": graph_color,
            "strength": strength,
            "normal_y": normal_y,
            "overrides": effective,
        },
        "review_pages": ["overview", "normal"] + (["metallic"] if is_metal else []),
        "offline_note": "Requires online catalog and graph preflight. No writes or render performed.",
        "limitations": [],
    }
    if "ambientocclusion" in outputs:
        report["review_pages"].append("ao")
    if "translucency" in outputs:
        report["review_pages"].append("sss")
        report["limitations"].append(
            "Scalar translucency mask only. Enable SSS and check the scattering scale."
        )
    if "emissive" in outputs:
        report["limitations"].append(
            "Bind RGB emissive separately. Check emission with bloom disabled."
        )
    if not assembly["coats"] and strength != 1:
        report["warnings"] = [
            "Strength ignored on a substrate without a coverage layer."
        ]
    if is_metal:
        report["limitations"].append(
            "Surface grain only. No anisotropy level or angle is generated."
        )
    if gaps:
        reasons = {}
        for channel in gaps:
            if channel.startswith("anisotrop"):
                reasons["anisotropy"] = "unsupported_by_assembly"
            elif channel in ("sss", "translucency", "scatteringdistancescale"):
                reasons["sss"] = "unsupported_by_assembly"
        attach(report, reasons)
    if not gaps and detail == "full":
        report["next_tool"] = "sd_build_graph_batch"
        report["build_args"] = dict(dsl, dry_run=True)
    elif not gaps:
        # The caller supplies graph_id and expected_revision from the live graph.
        report["next_tool"] = "sd_apply_recipe"
        options = {
            "base": base,
            "overrides": overrides or None,
            "strength": strength if strength != 1 else None,
            "color": color if custom_color else None,
            "color_space": color_space if color_space != "raw" else None,
            "normal_y": normal_y if normal_y != "directx" else None,
            "output_nodes": targets or None,
            "required_channels": required_channels or None,
        }
        report["apply_args"] = {"recipe_id": id, "dry_run": True}
        report["apply_args"].update({k: v for k, v in options.items() if v is not None})
    return report
