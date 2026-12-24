from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

MAX_SBS_FILE_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_XML_DEPTH = 64
MAX_PARSE_SECONDS = 5.0

# Substance Designer .sbs XML <type v="..."/> bitmask mapping (verified on Designer 15.1.3)
SBS_PARAM_TYPE_MAP: dict[int, tuple[str, bool, Optional[str]]] = {
    1: ("image_color", True, "color"),
    2: ("image_grayscale", True, "grayscale"),
    4: ("bool", False, None),
    16: ("int", False, None),
    32: ("int2", False, None),
    64: ("int3", False, None),
    128: ("int4", False, None),
    256: ("float", False, None),
    512: ("float2", False, None),
    1024: ("float3", False, None),
    2048: ("float4", False, None),
    4096: ("string", False, None),
}

_FORBIDDEN_XML_DECL = re.compile(rb"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)


class SBSParseError(Exception):
    """Raised when an .sbs XML file fails security limits or XML parsing."""


def _attr_v(elem: Optional[ET.Element], child_tag: str, default: str = "") -> str:
    if elem is None:
        return default
    child = elem.find(child_tag)
    if child is None:
        return default
    return str(child.attrib.get("v", default))


def _parse_default_value(param_elem: ET.Element) -> Any:
    dv = param_elem.find("defaultValue")
    if dv is None:
        return None
    for child in dv:
        tag = child.tag
        raw = child.attrib.get("v")
        if raw is None:
            continue
        if tag == "constantValueBool":
            return raw in ("1", "true", "True")
        if tag == "constantValueInt1":
            try:
                return int(raw)
            except ValueError:
                return raw
        if tag in ("constantValueInt2", "constantValueInt3", "constantValueInt4"):
            try:
                return [int(x) for x in raw.split()]
            except ValueError:
                return raw
        if tag == "constantValueFloat1":
            try:
                return float(raw)
            except ValueError:
                return raw
        if tag in ("constantValueFloat2", "constantValueFloat3", "constantValueFloat4"):
            try:
                return [float(x) for x in raw.split()]
            except ValueError:
                return raw
        if tag == "constantValueString":
            return raw
    return None


def _parse_widget_meta(param_elem: ET.Element) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    widget = param_elem.find("defaultWidget")
    if widget is None:
        return meta
    w_name = _attr_v(widget, "name")
    if w_name:
        meta["widget"] = w_name
    opts = widget.find("options")
    if opts is None:
        return meta
    enum_items: dict[str, int] = {}
    for opt in opts.findall("option"):
        name = _attr_v(opt, "name")
        val = _attr_v(opt, "value")
        if name in ("min", "max", "step"):
            try:
                meta[name] = float(val) if "." in val else int(val)
            except ValueError:
                pass
        elif name == "default" and val:
            continue
        elif name and val:
            # Combobox / dropdown entries in .sbs XML use <option><name v="..."/><value v="0"/></option>
            if w_name in ("combobox", "dropdownlist", "buttons"):
                try:
                    enum_items[name] = int(val)
                except ValueError:
                    pass
    if enum_items:
        meta["enum"] = enum_items
    return meta


def parse_sbs_file(sbs_path: Path, *, max_bytes: int = MAX_SBS_FILE_BYTES) -> list[dict[str, Any]]:
    """Safely parse a Substance .sbs XML file and extract all compositing graph schemas.

    Rejects oversized files, DTD/ENTITY declarations, and excessive XML depth.
    Preserves exact identifier case.
    """
    t0 = time.monotonic()
    size = sbs_path.stat().st_size
    if size <= 0 or size > max_bytes:
        raise SBSParseError(f"File size {size} exceeds limit ({max_bytes} bytes)")

    with sbs_path.open("rb") as fh:
        raw_bytes = fh.read(max_bytes + 1)
    if len(raw_bytes) > max_bytes or b"\x00" in raw_bytes:
        raise SBSParseError("Expected bounded, ASCII-compatible XML without NUL bytes")
    if _FORBIDDEN_XML_DECL.search(raw_bytes):
        raise SBSParseError("Rejected .sbs file containing forbidden DOCTYPE/ENTITY declaration")

    # Iterative depth-guarded XML parsing.
    depth = 0
    root: Optional[ET.Element] = None
    try:
        from io import BytesIO

        for event, elem in ET.iterparse(BytesIO(raw_bytes), events=("start", "end")):
            if (time.monotonic() - t0) > MAX_PARSE_SECONDS:
                raise SBSParseError(f"XML parse exceeded timeout ({MAX_PARSE_SECONDS}s)")
            if event == "start":
                depth += 1
                if depth > MAX_XML_DEPTH:
                    raise SBSParseError(f"XML nesting exceeds maximum depth ({MAX_XML_DEPTH})")
                if root is None:
                    root = elem
            else:
                depth -= 1
    except (ET.ParseError, LookupError) as exc:
        raise SBSParseError(f"Malformed XML: {exc}") from exc

    if root is None:
        return []

    graphs_out: list[dict[str, Any]] = []
    for graph_elem in root.findall(".//content/graph"):
        gid = _attr_v(graph_elem, "identifier")
        if not gid:
            continue

        attrs = graph_elem.find("attributes")
        label = _attr_v(attrs, "label", gid)
        category = _attr_v(attrs, "category", "Library")
        description = _attr_v(attrs, "description", "")
        tags_raw = _attr_v(attrs, "tags", "")
        tags = [t.strip() for t in re.split(r"[;,|]+", tags_raw) if t.strip()]
        hide_raw = _attr_v(attrs, "hideInLibrary", "0")
        hide_in_library = hide_raw in ("1", "true", "True")

        inputs: list[dict[str, Any]] = []
        paraminputs = graph_elem.find("paraminputs")
        if paraminputs is not None:
            for pi in paraminputs.findall("paraminput"):
                pid = _attr_v(pi, "identifier")
                if not pid:
                    continue
                pi_attrs = pi.find("attributes")
                pi_label = _attr_v(pi_attrs, "label", pid)
                pi_desc = _attr_v(pi_attrs, "description", "")
                type_code_str = _attr_v(pi, "type", "0")
                try:
                    type_code = int(type_code_str)
                except ValueError:
                    type_code = 0
                type_name, connectable, channel = SBS_PARAM_TYPE_MAP.get(
                    type_code, (f"type_{type_code}", False, None)
                )
                entry: dict[str, Any] = {
                    "id": pid,
                    "label": pi_label,
                    "type": type_name,
                    "connectable": connectable,
                }
                if channel is not None:
                    entry["channel"] = channel
                if pi_desc:
                    entry["description"] = pi_desc
                if not connectable:
                    default_val = _parse_default_value(pi)
                    if default_val is not None:
                        entry["default"] = default_val
                    entry.update(_parse_widget_meta(pi))
                inputs.append(entry)

        outputs: list[dict[str, Any]] = []
        graph_outputs = graph_elem.find("graphOutputs")
        if graph_outputs is not None:
            for go in graph_outputs.findall("graphoutput"):
                oid = _attr_v(go, "identifier")
                if not oid:
                    continue
                go_attrs = go.find("attributes")
                go_label = _attr_v(go_attrs, "label", oid)
                ch_code = _attr_v(go, "channels", "0")
                ch_type = "color" if ch_code == "1" else ("grayscale" if ch_code == "2" else "any")
                outputs.append(
                    {
                        "id": oid,
                        "label": go_label,
                        "type": f"image_{ch_type}",
                        "channel": ch_type,
                        "connectable": True,
                    }
                )

        graphs_out.append(
            {
                "identifier": gid,
                "label": label,
                "category": category,
                "description": description,
                "tags": tags,
                "hide_in_library": hide_in_library,
                "inputs": inputs,
                "outputs": outputs,
            }
        )

    return graphs_out
