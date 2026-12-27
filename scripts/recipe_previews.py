"""Rebuild bundled sample PNGs using Designer 2025 CLI without opening the editor."""

import argparse
import itertools
import json
import hashlib
from io import BytesIO
from sd_mcp_server.recipes.thumbnail import fingerprint, DIRECTORY, sample_fixture
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageStat
from sd_mcp_server.catalog.atomic_nodes import atomic_params
from sd_mcp_server.recipes import load_recipe_catalog
from sd_mcp_server.sat import SATBackend


def _atomic(node, pins, pin_id, spec, color=False):
    kind = spec["type"].split("::")[-1]
    pin = ET.SubElement(pins, "compOutput")
    _value(pin, "uid", pin_id)
    _value(pin, "comptype", 1 if color or kind in ("normal", "gradient") or spec["params"].get("colorswitch") else 2)
    impl = ET.SubElement(ET.SubElement(node, "compImplementation"), "compFilter")
    _value(impl, "filter", kind)
    params = ET.SubElement(impl, "parameters")
    for key, value in atomic_params(spec["type"], spec["params"]).items():
        param = ET.SubElement(params, "parameter")
        _value(param, "name", key)
        _value(param, "relativeTo", 0)
        tag = "Float1"
        if isinstance(value, list):
            tag = "Float4"
            value = " ".join(map(str, value))
        elif key in {"inversedy", "input2alpha", "colorswitch"}:
            tag = "Bool"
            value = int(value)
        elif key == "blendingmode":
            tag = "Int32"
        _value(ET.SubElement(param, "paramValue"), "constantValue" + tag, value)


def _value(parent, name, value):
    ET.SubElement(parent, name, v=str(value))


def _package(recipes, packages, target):
    """Translate recipe instances and atomic filters into a temporary SAT fixture."""
    ids = itertools.count(1000)
    pkg = ET.Element("package")
    _value(pkg, "identifier", "atlas")
    _value(pkg, "formatVersion", "1.1.0.202502")
    _value(pkg, "fileUID", "{" + str(uuid.uuid4()) + "}")
    _value(pkg, "versionUID", 0)
    deps = ET.SubElement(pkg, "dependencies")
    content = ET.SubElement(pkg, "content")
    libraries = {}
    for recipe in recipes:
        graph = ET.SubElement(content, "graph")
        _value(graph, "identifier", recipe["id"])
        _value(graph, "uid", next(ids))
        outputs = ET.SubElement(graph, "graphOutputs")
        nodes = ET.SubElement(graph, "compNodes")
        sources = {}
        color_sources = set()

        def connect(node, pin, source, sources=sources):
            connections = node.find("connections")
            if connections is None:
                connections = ET.SubElement(node, "connections")
            edge = ET.SubElement(connections, "connection")
            _value(edge, "identifier", pin)
            _value(edge, "connRef", sources[source][0])
            _value(edge, "connRefOutput", sources[source][1])

        dsl = recipe["batch_dsl"]
        for spec in dsl["nodes"]:
            node = ET.SubElement(nodes, "compNode")
            node_id = next(ids)
            _value(node, "uid", node_id)
            for edge in dsl["connections"]:
                ref, pin = edge["to"].split(".")
                if ref == spec["ref"]:
                    connect(node, pin, edge["from"])
            _value(ET.SubElement(node, "GUILayout"), "gpos", f"{node_id} 0 0")
            pins = ET.SubElement(node, "compOutputs")
            if spec["type"].startswith("sbs::"):
                pin_id = next(ids)
                sources[spec["ref"] + ".unique_filter_output"] = node_id, pin_id
                # An intensity mask does not determine the warped image's channel type.
                image_pin = {"blend": "destination", "directionalwarp": "input1"}.get(
                    spec["type"].split("::")[-1]
                )
                color = image_pin is not None and any(
                    edge["to"] == f"{spec['ref']}.{image_pin}" and edge["from"] in color_sources
                    for edge in dsl["connections"]
                )
                _atomic(node, pins, pin_id, spec, color)
                if pins.find("compOutput/comptype").get("v") == "1":
                    color_sources.add(spec["ref"] + ".unique_filter_output")
                continue
            path, name = spec["type"].removeprefix("library://builtin/").split("#")
            assert Path(path).name == path
            if path not in libraries:
                dep = ET.SubElement(deps, "dependency")
                uid = next(ids)
                _value(dep, "filename", "sbs://" + path)
                _value(dep, "uid", uid)
                _value(dep, "type", "package")
                _value(dep, "fileUID", 0)
                _value(dep, "versionUID", 0)
                libraries[path] = uid, ET.parse(packages / path)
            dep_id, library = libraries[path]
            definition = next(
                g for g in library.findall("content/graph") if g.find("identifier").get("v") == name
            )
            instance = ET.SubElement(ET.SubElement(node, "compImplementation"), "compInstance")
            _value(instance, "path", f"pkg:///{name}?dependency={dep_id}")
            params = ET.SubElement(instance, "parameters")
            types = {
                p.find("identifier").get("v"): p.find("defaultValue")[0].tag
                for p in definition.findall("paraminputs/paraminput")
                if p.find("defaultValue/*") is not None
            }
            for key, value in spec["params"].items():
                param = ET.SubElement(params, "parameter")
                _value(param, "name", key)
                _value(param, "relativeTo", 0)
                _value(
                    ET.SubElement(param, "paramValue"),
                    types[key],
                    " ".join(map(str, value))
                    if isinstance(value, list)
                    else int(value)
                    if isinstance(value, bool)
                    else value,
                )
            bridges = ET.SubElement(instance, "outputBridgings")
            for output in definition.findall("graphOutputs/graphoutput"):
                name = output.find("identifier").get("v")
                pin_id = next(ids)
                sources[spec["ref"] + "." + name] = node_id, pin_id
                pin = ET.SubElement(pins, "compOutput")
                _value(pin, "uid", pin_id)
                _value(pin, "comptype", 2 if output.find("channels") is not None else 1)
                if output.find("channels") is None:
                    color_sources.add(spec["ref"] + "." + name)
                bridge = ET.SubElement(bridges, "outputBridging")
                _value(bridge, "uid", pin_id)
                _value(bridge, "identifier", name)
        base = ET.SubElement(ET.SubElement(graph, "baseParameters"), "parameter")
        _value(base, "name", "tiling")
        _value(base, "relativeTo", 0)
        _value(ET.SubElement(base, "paramValue"), "constantValueInt32", 3)
        roots = ET.SubElement(ET.SubElement(graph, "root"), "rootOutputs")
        for usage, source in recipe["outputs"].items():
            output_id = next(ids)
            output = ET.SubElement(outputs, "graphoutput")
            _value(output, "identifier", usage)
            _value(output, "uid", output_id)
            if usage not in recipe.get("color_outputs", ()):
                _value(output, "channels", 2)
            node = ET.SubElement(nodes, "compNode")
            _value(node, "uid", next(ids))
            connect(node, "inputNodeOutput", source)
            _value(ET.SubElement(node, "GUILayout"), "gpos", f"{output_id} 0 0")
            _value(
                ET.SubElement(ET.SubElement(node, "compImplementation"), "compOutputBridge"),
                "output",
                output_id,
            )
            root = ET.SubElement(roots, "rootOutput")
            _value(root, "output", output_id)
            _value(root, "format", 0)
            _value(root, "usertag", "")
    ET.ElementTree(pkg).write(target, encoding="utf-8", xml_declaration=True)


def render(designer, work):
    recipes = [sample_fixture(r) for r in load_recipe_catalog()["recipes"]]
    _package(recipes, designer / "resources/packages", work / "atlas.sbs")
    sat = SATBackend(allowed_roots=[work], sat_dir=designer)
    cooked = sat.cook_sbs_to_sbsar(sbs_path="atlas.sbs", output_dir=".")
    sat.render_sbsar_variants(sbsar_path=cooked["output_sbsar"], output_dir=".", output_size_log2=8)
    for recipe in recipes:
        rid = recipe["id"]
        port = next(iter(recipe["outputs"]))
        with Image.open(work / "default" / f"atlas_{rid}_{port}.png") as image:
            pixels = (
                image.point(lambda v: v / 256).convert("L") if image.mode == "I;16" else image.convert("L")
            )
            yield recipe, pixels.resize((160, 160), Image.Resampling.LANCZOS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--designer-dir", type=Path, required=True)
    args = parser.parse_args()
    manifest = {}
    pngs = {}
    with TemporaryDirectory() as temp:
        for recipe, image in render(args.designer_dir, Path(temp)):
            rid = recipe["id"]
            if ImageStat.Stat(image).stddev[0] <= 1:
                raise ValueError(f"Flat thumbnail: {rid}")
            buffer = BytesIO()
            image.save(buffer, format="PNG", optimize=True)
            pngs[rid] = buffer.getvalue()
            manifest[rid] = {
                "port": next(iter(recipe["outputs"])),
                "sample_height": recipe["sample"],
                "fingerprint": fingerprint(recipe),
                "sha256": hashlib.sha256(pngs[rid]).hexdigest(),
            }
    DIRECTORY.mkdir(exist_ok=True)
    for rid, png in pngs.items():
        (DIRECTORY / f"{rid}.png").write_bytes(png)
    (DIRECTORY / "index.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf8", newline="\n"
    )
    print(len(pngs), "previews,", sum(map(len, pngs.values())), "bytes")


if __name__ == "__main__":
    main()
