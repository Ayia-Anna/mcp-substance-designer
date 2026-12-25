from __future__ import annotations

import os
import re
import secrets
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from functools import partial
from pathlib import Path
from typing import Any, Optional

from ..instances import _restrict_dir_permissions, _restrict_file_permissions
from ..protocol import BridgeRPCError, ErrorCode
from ..revisions import (
    HandleRegistry,
    compute_graph_revision,
    compute_package_revision,
    verify_expected_revision,
)
from ..sd_env import SDEnv, check_compute_budget, connection_endpoints, validate_workspace_path
from ..sd_value_codec import SDValueCodec
from ..sdk_errors import SDK_ERRORS
from ..texture_io import cleanup_expired_previews, get_preview_tmp_root
from .viewport import capture, describe_view, locate_widget
from .nodes import NodeHandlers, _connect, _get_node_or_error, _invalid

ALLOWED_BITMAP_EXTS = frozenset({".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff", ".exr", ".bmp", ".psd"})
ALLOWED_EXPORT_FORMATS = frozenset({"png", "tga", "exr", "tif"})
MAX_FUNCTION_AST_NODES = 64
MAX_FUNCTION_AST_DEPTH = 16

def _validate_svg(path: Path) -> None:
    limit = 8 * 1024 * 1024
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    denied = BridgeRPCError(
        ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED",
        "Only static UTF-8 SVGs up to 8 MiB with local fragment references are allowed.",
    )
    if len(raw) > limit or b"\x00" in raw or re.search(rb"<!\s*(DOCTYPE|ENTITY)|<\?(?!xml\s)", raw, re.I):
        raise denied
    try:
        root = ET.fromstring(raw.decode("utf-8-sig"))
    except (UnicodeError, ET.ParseError) as exc:
        raise _invalid("Invalid SVG document.") from exc
    if root.tag.rsplit("}", 1)[-1] != "svg":
        raise _invalid("Expected an SVG root element.")
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1].lower()
        if tag in {"script", "foreignobject", "set", "discard"} or tag.startswith("animate"):
            raise denied
        for key, value in element.attrib.items():
            name = key.rsplit("}", 1)[-1].lower()
            if name.startswith("on") or name == "base":
                raise denied
            if name in {"href", "src"} and not value.strip().startswith("#"):
                raise denied
        for value in (*element.attrib.values(), element.text if tag == "style" else ""):
            if value and re.search(r"""(?i)@import|\\|/\*|url\s*\((?!\s*['"]?#)""", value):
                raise denied


# Maps scalar/vector SDType names -> (get_* node id, const_* node id, sd_type_factory_name)
FUNCTION_TYPE_MAP: dict[str, tuple[str, str, str]] = {
    "bool": ("sbs::function::get_bool", "sbs::function::const_bool", "SDTypeBool"),
    "int": ("sbs::function::get_integer1", "sbs::function::const_int1", "SDTypeInt"),
    "int32": ("sbs::function::get_integer1", "sbs::function::const_int1", "SDTypeInt"),
    "int2": ("sbs::function::get_integer2", "sbs::function::const_int2", "SDTypeInt2"),
    "int3": ("sbs::function::get_integer3", "sbs::function::const_int3", "SDTypeInt3"),
    "int4": ("sbs::function::get_integer4", "sbs::function::const_int4", "SDTypeInt4"),
    "float": ("sbs::function::get_float1", "sbs::function::const_float1", "SDTypeFloat"),
    "float2": ("sbs::function::get_float2", "sbs::function::const_float2", "SDTypeFloat2"),
    "float3": ("sbs::function::get_float3", "sbs::function::const_float3", "SDTypeFloat3"),
    "float4": ("sbs::function::get_float4", "sbs::function::const_float4", "SDTypeFloat4"),
    "colorrgba": ("sbs::function::get_float4", "sbs::function::const_float4", "SDTypeFloat4"),
    "string": ("sbs::function::get_string", "sbs::function::const_string", "SDTypeString"),
}

AST_BINARY_OPS: dict[str, str] = {
    "add": "sbs::function::add",
    "sub": "sbs::function::sub",
    "mul": "sbs::function::mul",
    "div": "sbs::function::div",
    "min": "sbs::function::min",
    "max": "sbs::function::max",
    "dot": "sbs::function::dot",
}

AST_UNARY_OPS: dict[str, str] = {
    "neg": "sbs::function::neg",
    "abs": "sbs::function::abs",
    "floor": "sbs::function::floor",
    "ceil": "sbs::function::ceil",
    "sin": "sbs::function::sin",
    "cos": "sbs::function::cos",
    "sqrt": "sbs::function::sqrt",
}

AST_TERNARY_OPS: dict[str, str] = {
    "lerp": "sbs::function::lerp",
    "if_else": "sbs::function::ifelse",
}


def _iter_sd_array(arr: Any) -> list[Any]:
    if arr is None:
        return []
    if hasattr(arr, "getSize") and hasattr(arr, "getItem"):
        return [arr.getItem(i) for i in range(arr.getSize())]
    return list(arr)


def _make_sd_type(env: SDEnv, type_name: str) -> Any:
    if hasattr(env, "make_sd_type"):
        return env.make_sd_type(type_name)
    key = type_name.strip().lower()
    if key not in FUNCTION_TYPE_MAP:
        raise _invalid(f"Unsupported exposed parameter type: {type_name!r}")
    cls_name = FUNCTION_TYPE_MAP[key][2]
    mod_name = f"sd.api.{cls_name.lower()}"
    mod = __import__(mod_name, fromlist=[cls_name])
    return getattr(mod, cls_name).sNew()


def _make_string_sd_value(env: SDEnv, text: str) -> Any:
    if hasattr(env, "make_string_value"):
        return env.make_string_value(text)
    from sd.api.sdvaluestring import SDValueString

    return SDValueString.sNew(text)


def _make_embed_method(env: SDEnv, method_str: str) -> Any:
    mapping = {
        "linked": 1,
        "copied_and_linked": 2,
        "binary_embedded": 3,
    }
    key = str(method_str or "linked").strip().lower()
    if key not in mapping:
        raise _invalid(
            f"Unsupported embed_method {method_str!r}. Expected 'linked', 'copied_and_linked', or 'binary_embedded'."
        )
    if hasattr(env, "make_embed_method"):
        return env.make_embed_method(key)
    from sd.api.sdresource import EmbedMethod

    return EmbedMethod(mapping[key])


def _require_free_parameter(node, prop):
    if prop.isConnectable() or (hasattr(prop, "isReadOnly") and prop.isReadOnly()):
        raise _invalid("Expected a writable, non-connectable parameter.")
    if node.getPropertyGraph(prop) is not None:
        raise BridgeRPCError(
            ErrorCode.FUNCTION_ONLY, "FUNCTION_ONLY",
            "Existing function graphs cannot be replaced safely. Choose an unbound parameter.",
        )


def _compile_ast_into_function_graph(
    func_graph: Any,
    ast_node: dict[str, Any],
    env: SDEnv,
    codec: SDValueCodec,
) -> tuple[Any, int]:
    """Recursively compile a bounded JSON expression AST into `SDSBSFunctionGraph` nodes."""
    cat = env.get_property_category()
    state = {"count": 0}

    def _build(expr: Any, depth: int) -> Any:
        if depth > MAX_FUNCTION_AST_DEPTH:
            raise _invalid(f"Function AST exceeds maximum nesting depth ({MAX_FUNCTION_AST_DEPTH}).")
        if not isinstance(expr, dict) or "op" not in expr:
            raise _invalid("Each function AST node must be an object with an 'op' field.")
        state["count"] += 1
        if state["count"] > MAX_FUNCTION_AST_NODES:
            raise _invalid(f"Function AST exceeds maximum node limit ({MAX_FUNCTION_AST_NODES}).")

        op = str(expr["op"]).strip().lower()

        if op == "const":
            if "value" not in expr:
                raise _invalid("const requires a value.")
            vtype = str(expr.get("type", "float")).strip().lower()
            if vtype not in FUNCTION_TYPE_MAP:
                raise _invalid(f"Unsupported const type {vtype!r}")
            node_def = FUNCTION_TYPE_MAP[vtype][1]
            node = func_graph.newNode(node_def)
            prop = node.getPropertyFromId("__constant__", cat.Input)
            if prop is None:
                raise BridgeRPCError(
                    ErrorCode.PROPERTY_NOT_FOUND,
                    "PROPERTY_NOT_FOUND",
                    f"Function node '{node_def}' missing '__constant__' input.",
                )
            node.setInputPropertyValueFromId("__constant__", codec.json_to_sd_value(prop, expr["value"]))
            return node

        if op == "get_var":
            vtype = str(expr.get("type", "float")).strip().lower()
            var_name = expr.get("name")
            if not isinstance(var_name, str) or not var_name.strip():
                raise _invalid("get_var requires a non-empty string 'name'.")
            if vtype not in FUNCTION_TYPE_MAP:
                raise _invalid(f"Unsupported get_var type {vtype!r}")
            node_def = FUNCTION_TYPE_MAP[vtype][0]
            node = func_graph.newNode(node_def)
            node.setInputPropertyValueFromId("__constant__", _make_string_sd_value(env, var_name.strip()))
            return node

        if op in AST_UNARY_OPS:
            if "a" not in expr:
                raise _invalid(f"Unary op '{op}' requires operand 'a'.")
            child = _build(expr["a"], depth + 1)
            node = func_graph.newNode(AST_UNARY_OPS[op])
            out_pin = _first_func_output(child, cat)
            _connect(child, out_pin, node, "a")
            return node

        if op in AST_BINARY_OPS:
            if "a" not in expr or "b" not in expr:
                raise _invalid(f"Binary op '{op}' requires operands 'a' and 'b'.")
            ca = _build(expr["a"], depth + 1)
            cb = _build(expr["b"], depth + 1)
            node = func_graph.newNode(AST_BINARY_OPS[op])
            _connect(ca, _first_func_output(ca, cat), node, "a")
            _connect(cb, _first_func_output(cb, cat), node, "b")
            return node

        if op in AST_TERNARY_OPS:
            if op == "lerp":
                keys = ("a", "b", "x")
                pin_names = ("a", "b", "x")
            else:
                keys = ("cond", "if_true", "if_false")
                pin_names = ("condition", "ifpath", "elsepath")
            for k in keys:
                if k not in expr:
                    raise _invalid(f"Ternary op '{op}' requires operand '{k}'.")
            node = func_graph.newNode(AST_TERNARY_OPS[op])
            for k, pin in zip(keys, pin_names, strict=True):
                child = _build(expr[k], depth + 1)
                _connect(child, _first_func_output(child, cat), node, pin)
            return node

        raise _invalid(f"Unsupported function AST op: {op!r}")

    root_node = _build(ast_node, 0)
    func_graph.setOutputNode(root_node, True)
    return root_node, state["count"]


def _first_func_output(node: Any, cat: Any) -> str:
    outs = _iter_sd_array(node.getProperties(cat.Output))
    if outs:
        return str(outs[0].getId())
    return "unique_filter_output"


def _deliver_files(jobs, overwrite):
    """Stage in the destination filesystem. Commit only after every writer succeeds."""
    directory = jobs[0][0].parent
    directory.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".sd-export-", dir=directory))
    committed = []
    preserve = False
    try:
        for target, write in jobs:
            temp = staging / target.name
            write(str(temp))
            if temp.is_symlink() or not temp.is_file() or not temp.stat().st_size:
                raise BridgeRPCError(
                    ErrorCode.INTERNAL_ERROR, "INTERNAL_ERROR", f"Exporter produced no data for {target.name}."
                )
        for index, (target, _) in enumerate(jobs):
            temp = staging / target.name
            backup = None
            if overwrite and target.exists():
                if target.is_symlink() or not target.is_file():
                    raise _invalid("Export target must be a regular file.")
                backup = staging / f"{index}.bak"
                shutil.copy2(target, backup)
                os.replace(temp, target)
            elif os.name == "nt":
                os.rename(temp, target)  # Windows refuses an existing destination.
            else:
                os.link(temp, target)
            committed.append((target, backup))
    except SDK_ERRORS as exc:
        for target, backup in reversed(committed):
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(backup, target)
            except OSError:
                preserve = True
        if preserve:
            raise BridgeRPCError(
                ErrorCode.RECOVERY_INCOMPLETE, "RECOVERY_INCOMPLETE",
                f"Export rollback incomplete. Inspect backups in {staging}.",
            ) from exc
        if isinstance(exc, BridgeRPCError):
            raise
        raise BridgeRPCError(ErrorCode.INTERNAL_ERROR, "INTERNAL_ERROR", f"Export failed: {exc}") from exc
    finally:
        if not preserve:
            shutil.rmtree(staging, ignore_errors=True)


def _output_texture(node, cat):
    for prop in node.getProperties(cat.Output) or []:
        value = node.getPropertyValue(prop)
        if value is not None and hasattr(value, "get"):
            texture = value.get()
            if hasattr(texture, "save"):
                return texture
    # Some Output definitions expose only the incoming texture connection.
    for prop in node.getProperties(cat.Input) or []:
        if prop.isConnectable():
            for conn in node.getPropertyConnections(prop) or []:
                source, pin, _, _ = connection_endpoints(conn)
                value = source.getPropertyValue(source.getPropertyFromId(pin, cat.Output))
                if value is not None and hasattr(value, "get"):
                    return value.get()
    return None


class Phase3Handlers:
    """Phase 3 advanced authoring, viewport capture, export, SBSAR publishing, and presets."""

    def __init__(
        self,
        *,
        instance_id: str,
        env: SDEnv,
        handles: HandleRegistry,
        codec: SDValueCodec,
        node_handlers: NodeHandlers,
        state_dir: Optional[Path] = None,
    ) -> None:
        self.instance_id = instance_id
        self.env = env
        self.handles = handles
        self.codec = codec
        self.nodes = node_handlers
        self.state_dir = state_dir
        self._active_thumb_generators: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 1. Expose Parameter & Function Graph (Domain 6)
    # ------------------------------------------------------------------
    def expose_parameter(self, params: dict[str, Any]) -> dict[str, Any]:
        node_id = params.get("node_id")
        param_id = params.get("param_id")
        expose_id = params.get("expose_id")
        label = params.get("label") or expose_id
        group = params.get("group")
        min_val = params.get("min")
        max_val = params.get("max")
        step_val = params.get("step")
        clamp_val = params.get("clamp")
        default_val = params.get("default")

        for field_name, val in (("node_id", node_id), ("param_id", param_id), ("expose_id", expose_id)):
            if not isinstance(val, str) or not val.strip():
                raise _invalid(f"expose_parameter requires non-empty string '{field_name}'.")

        gid, graph, before = self.nodes._target(params)
        cat = self.env.get_property_category()
        node = _get_node_or_error(graph, str(node_id))
        prop = node.getPropertyFromId(str(param_id), cat.Input)
        if prop is None:
            raise BridgeRPCError(
                ErrorCode.PROPERTY_NOT_FOUND,
                "PROPERTY_NOT_FOUND",
                f"Input parameter '{param_id}' not found on node '{node_id}'.",
            )
        _require_free_parameter(node, prop)

        clean_expose_id = str(expose_id).strip()
        if graph.getPropertyFromId(clean_expose_id, cat.Input) is not None:
            raise _invalid(f"Graph input '{clean_expose_id}' already exists on graph '{gid}'.")

        sd_type = prop.getType()
        type_id = str(sd_type.getId()).lower() if (sd_type is not None and hasattr(sd_type, "getId")) else "float"
        if type_id not in FUNCTION_TYPE_MAP:
            raise BridgeRPCError(
                ErrorCode.TYPE_CONVERSION_ERROR,
                "TYPE_CONVERSION_ERROR",
                f"Exposing property of type '{type_id}' is not supported.",
            )

        if default_val is None and not prop.isFunctionOnly():
            default_val = self.codec.sd_value_to_json(node.getPropertyValue(prop))
        get_node_def = FUNCTION_TYPE_MAP[type_id][0]
        target_sd_type = _make_sd_type(self.env, type_id)

        with self.nodes._edit(f"MCP: Expose {clean_expose_id}", gid, graph, before) as inverse:
            graph_prop = graph.newProperty(clean_expose_id, target_sd_type, cat.Input)
            if graph_prop is None:
                raise BridgeRPCError(
                    ErrorCode.INTERNAL_ERROR,
                    "INTERNAL_ERROR",
                    f"Designer failed to create graph input property '{clean_expose_id}'.",
                )
            inverse.append(partial(graph.deleteProperty, graph_prop))

            # Apply annotations if supported by graph
            if hasattr(graph, "setPropertyAnnotationValueFromId"):
                ann_updates: list[tuple[str, Any]] = [("label", str(label))]
                if group is not None:
                    ann_updates.append(("group", str(group)))
                if min_val is not None:
                    ann_updates.append(("min", float(min_val) if "float" in type_id else int(min_val)))
                if max_val is not None:
                    ann_updates.append(("max", float(max_val) if "float" in type_id else int(max_val)))
                if step_val is not None:
                    ann_updates.append(("step", float(step_val) if "float" in type_id else int(step_val)))
                if clamp_val is not None:
                    ann_updates.append(("clamp", bool(clamp_val)))

                available_anns = {
                    str(a.getId()): a for a in _iter_sd_array(graph.getPropertyAnnotations(graph_prop))
                } if hasattr(graph, "getPropertyAnnotations") else {}
                for ann_id, ann_val in ann_updates:
                    ann_prop = available_anns.get(ann_id)
                    if ann_prop is not None:
                        graph.setPropertyAnnotationValueFromId(
                            graph_prop, ann_id, self.codec.json_to_sd_value(ann_prop, ann_val)
                        )

            if default_val is not None:
                graph.setInputPropertyValueFromId(
                    clean_expose_id, self.codec.json_to_sd_value(graph_prop, default_val)
                )

            func_graph = node.newPropertyGraph(prop, "SDSBSFunctionGraph")
            if func_graph is None:
                raise BridgeRPCError(
                    ErrorCode.INTERNAL_ERROR,
                    "INTERNAL_ERROR",
                    f"Failed to create SDSBSFunctionGraph on '{node_id}.{param_id}'.",
                )
            inverse.append(partial(node.deletePropertyGraph, prop))

            get_node = func_graph.newNode(get_node_def)
            if get_node is None:
                raise BridgeRPCError(
                    ErrorCode.NODE_DEFINITION_NOT_FOUND,
                    "NODE_DEFINITION_NOT_FOUND",
                    f"Function node '{get_node_def}' could not be created.",
                )
            get_node.setInputPropertyValueFromId("__constant__", _make_string_sd_value(self.env, clean_expose_id))
            # CRITICAL (verified on 15.1.3 sample_sbs_parameter_function.py): must mark output node!
            func_graph.setOutputNode(get_node, True)

            # Verify output binding took effect
            out_nodes = _iter_sd_array(func_graph.getOutputNodes()) if hasattr(func_graph, "getOutputNodes") else [get_node]
            if not any(str(n.getIdentifier()) == str(get_node.getIdentifier()) for n in out_nodes):
                raise BridgeRPCError(
                    ErrorCode.INTERNAL_ERROR,
                    "INTERNAL_ERROR",
                    "Function graph output node verification failed after setOutputNode(True).",
                )

        return self.nodes._result(
            gid,
            graph,
            expose_id=clean_expose_id,
            label=str(label),
            group=group,
            param_type=type_id,
            bound_node_id=str(node_id),
            bound_param_id=str(param_id),
            function_output_node_id=str(get_node.getIdentifier()),
        )

    def edit_function_graph(self, params: dict[str, Any]) -> dict[str, Any]:
        node_id = params.get("node_id")
        param_id = params.get("param_id")
        expression_ast = params.get("expression_ast")

        if not isinstance(node_id, str) or not node_id.strip():
            raise _invalid("edit_function_graph requires non-empty 'node_id'.")
        if not isinstance(param_id, str) or not param_id.strip():
            raise _invalid("edit_function_graph requires non-empty 'param_id'.")
        if not isinstance(expression_ast, dict):
            raise _invalid("edit_function_graph requires an 'expression_ast' object.")

        gid, graph, before = self.nodes._target(params)
        cat = self.env.get_property_category()
        node = _get_node_or_error(graph, str(node_id))
        prop = node.getPropertyFromId(str(param_id), cat.Input)
        if prop is None:
            raise BridgeRPCError(
                ErrorCode.PROPERTY_NOT_FOUND,
                "PROPERTY_NOT_FOUND",
                f"Input property '{param_id}' not found on node '{node_id}'.",
            )

        _require_free_parameter(node, prop)
        with self.nodes._edit(f"MCP: Edit Function Graph {node_id}.{param_id}", gid, graph, before) as inverse:
            func_graph = node.newPropertyGraph(prop, "SDSBSFunctionGraph")
            if func_graph is None:
                raise BridgeRPCError(
                    ErrorCode.INTERNAL_ERROR,
                    "INTERNAL_ERROR",
                    f"Designer failed to create SDSBSFunctionGraph for '{node_id}.{param_id}'.",
                )
            inverse.append(partial(node.deletePropertyGraph, prop))
            root_node, node_count = _compile_ast_into_function_graph(
                func_graph, expression_ast, self.env, self.codec
            )
            out_nodes = _iter_sd_array(func_graph.getOutputNodes()) if hasattr(func_graph, "getOutputNodes") else [root_node]
            if not any(str(n.getIdentifier()) == str(root_node.getIdentifier()) for n in out_nodes):
                raise BridgeRPCError(
                    ErrorCode.INTERNAL_ERROR,
                    "INTERNAL_ERROR",
                    "Function graph root node was not confirmed as output.",
                )

        return self.nodes._result(
            gid,
            graph,
            node_id=str(node_id),
            param_id=str(param_id),
            function_nodes_created=node_count,
            output_node_id=str(root_node.getIdentifier()),
        )

    # ------------------------------------------------------------------
    # 2. Viewport Capture (Domain 7 + Section 9.7 3-tier fallback)
    # ------------------------------------------------------------------
    def close_home_screen(self, params: dict[str, Any]) -> dict[str, Any]:
        from .. import qt_compat
        from .home import home_screen

        check_only = params.get("check_only",False)
        if type(check_only) is not bool:
            raise _invalid("check_only must be boolean")
        ui = self.env.get_ui_mgr()
        main = ui.getMainWindow() if hasattr(ui,"getMainWindow") else None
        return {"instance_id": self.instance_id, **home_screen(main,qt_compat.QtWidgets,check_only)}

    def view_state(self, params: dict[str, Any]) -> dict[str, Any]:
        ui = self.env.get_ui_mgr()
        main = ui.getMainWindow() if hasattr(ui, "getMainWindow") else None
        return {"instance_id": self.instance_id, **describe_view(main, params.get("diagnostics") is True)}

    def read_framebuffer(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.capture_viewport({"target": "3d_view"}, framebuffer_only=True)

    def capture_viewport(self, params: dict[str, Any], *, framebuffer_only: bool = False) -> dict[str, Any]:
        target = str(params.get("target") or "3d_view").strip().lower()
        if params.get("allow_screen_grab"):
            raise _invalid("Desktop capture is disabled.")
        if target not in ("3d_view", "2d_view", "graph_view", "main_window"):
            raise _invalid("target must be '3d_view', '2d_view', 'graph_view', or 'main_window'.")

        ui_mgr = self.env.get_ui_mgr()
        if ui_mgr is None or not hasattr(ui_mgr, "getMainWindow"):
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                "Qt UI Manager / MainWindow unavailable for viewport capture.",
                data={"target": target, "attempted": ["locate_main_window"]},
            )

        main_win = ui_mgr.getMainWindow()
        if (main_win is None or (hasattr(main_win, "isVisible") and not main_win.isVisible())
                or (hasattr(main_win, "isMinimized") and main_win.isMinimized())):
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                "Main window unavailable or minimized.",
                data={"target": target, "attempted": ["locate_main_window"]},
            )

        widget = self._locate_viewport_widget(ui_mgr, main_win, target)
        if widget is None:
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Could not locate visible Qt widget for target '{target}'.",
                data={"target": target, "attempted": ["locate_widget"]},
            )

        if hasattr(widget, "isVisible") and not widget.isVisible():
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Target widget '{target}' is currently hidden or minimized.",
                data={"target": target, "attempted": ["visibility_check"]},
            )

        cleanup_expired_previews(self.instance_id, state_dir=self.state_dir)
        req_id = f"cap_{secrets.token_hex(8)}"
        tmp_root = get_preview_tmp_root(self.instance_id, state_dir=self.state_dir)
        req_dir = tmp_root / req_id
        req_dir.mkdir(mode=0o700)
        _restrict_dir_permissions(req_dir)
        staging = req_dir / "capture.staging.png"
        final = req_dir / "capture.png"

        try:
            capture_method, attempts = capture(widget, target, framebuffer_only, staging)
            if not capture_method or not staging.is_file():
                raise BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"No usable frame for '{target}' (blank or unavailable).",
                    data={"target": target, "framebuffer_only": framebuffer_only, "attempted": attempts},
                )

            _restrict_file_permissions(staging)
            os.replace(staging, final)
        except BridgeRPCError:
            shutil.rmtree(req_dir, ignore_errors=True)
            raise
        except SDK_ERRORS as exc:
            shutil.rmtree(req_dir, ignore_errors=True)
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Viewport capture failed for '{target}': {exc}",
            ) from exc

        return {
            "instance_id": self.instance_id,
            "request_id": req_id,
            "relative_path": f"{req_id}/capture.png",
            "target": target,
            "capture_method": capture_method,
            "bytes": final.stat().st_size,
        }

    @staticmethod
    def _locate_viewport_widget(ui_mgr: Any, main_win: Any, target: str) -> Any:
        if target == "main_window":
            return main_win
        if target == "graph_view" and hasattr(ui_mgr, "getGraphView") and hasattr(ui_mgr, "getGraphViewIDCount"):
            try:
                for index in range(int(ui_mgr.getGraphViewIDCount())):
                    vid = int(ui_mgr.getGraphViewIDAt(index))
                    gv = ui_mgr.getGraphView(vid)
                    if gv is not None and gv.isVisible():
                        return gv
            except SDK_ERRORS:
                pass

        return locate_widget(main_win, target)

    # ------------------------------------------------------------------
    # 3. Bitmap Export & SBSAR Publishing (Domain 8)
    # ------------------------------------------------------------------
    def export_bitmaps(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        output_dir = params.get("output_dir")
        fmt = str(params.get("format") or "png").strip().lower()
        resolution = params.get("resolution", 2048)
        if type(resolution) is not int or not 1 <= resolution <= 4096:
            raise _invalid("resolution must be an integer between 1 and 4096.")
        channels = params.get("channels")
        allow_overwrite = params.get("allow_overwrite", False)

        if fmt not in ALLOWED_EXPORT_FORMATS:
            raise _invalid(f"Unsupported export format {fmt!r}. Allowed: {sorted(ALLOWED_EXPORT_FORMATS)}")
        if type(allow_overwrite) is not bool:
            raise _invalid("allow_overwrite must be a boolean.")
        if not isinstance(output_dir, str) or not output_dir.strip():
            raise _invalid("export_bitmaps requires a non-empty 'output_dir'.")

        dir_path = validate_workspace_path(
            output_dir,
            allowed_roots=self.env.get_allowed_roots(),
            allow_overwrite=True,
        )
        if channels is not None and (
            not isinstance(channels, list) or not channels or
            any(not isinstance(c, str) or not c.strip() for c in channels)
        ):
            raise _invalid("channels must be a non-empty list of identifiers.")

        gid, graph = self.handles.resolve_graph(graph_id, user_only=True)

        cat = self.env.get_property_category()
        desired_set = {str(c).lower() for c in channels} if channels else None
        graph_ident = str(graph.getIdentifier()) if hasattr(graph, "getIdentifier") else gid

        output_nodes = []
        for node in graph.getNodes() or []:
            definition = node.getDefinition()
            if definition is not None and str(definition.getId()) == "sbs::compositing::output":
                output_nodes.append(node)
        if not output_nodes:
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Graph '{gid}' has no Output nodes to export.",
            )

        graph_ident = re.sub(r"[^A-Za-z0-9_.-]+", "_", graph_ident)
        selected = []
        filenames = set()
        for idx, out_node in enumerate(output_nodes):
            id_prop = out_node.getPropertyFromId("identifier", cat.Annotation)
            ident = (
                str(self.codec.sd_value_to_json(out_node.getPropertyValue(id_prop)) or "")
                if id_prop is not None
                else ""
            ) or f"output_{idx}"

            if desired_set is not None and ident.lower() not in desired_set:
                continue

            safe_ident = re.sub(r"[^A-Za-z0-9_.-]+", "_", ident)
            filename = f"{graph_ident}_{safe_ident}.{fmt}"
            if filename.casefold() in filenames:
                raise _invalid(f"Duplicate bitmap filename: {filename}")
            filenames.add(filename.casefold())
            target = dir_path / filename
            resolved = validate_workspace_path(
                str(target), allowed_roots=self.env.get_allowed_roots(), allow_overwrite=allow_overwrite,
            )
            if resolved != target or target.is_symlink() or target.is_dir():
                raise _invalid(f"Invalid bitmap destination: {filename}")
            selected.append((out_node, ident, target))

        if desired_set:
            missing = desired_set - {ident.lower() for _, ident, _ in selected}
            if missing:
                raise _invalid(f"Unknown output channels: {sorted(missing)}")

        check_compute_budget(graph, resolution, self.env, self.codec)
        t0 = time.monotonic()
        try:
            graph.compute()
        except SDK_ERRORS as exc:
            raise BridgeRPCError(
                ErrorCode.COMPUTE_FAILED,
                "COMPUTE_FAILED",
                f"Graph compute failed prior to bitmap export: {exc}",
            ) from exc

        exported = []
        jobs = []
        for out_node, ident, target_file in selected:
            tex = _output_texture(out_node, cat)
            if not hasattr(tex, "save"):
                raise BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", f"No texture for output {ident}."
                )

            # Data maps & EXR save without display gamma transform (empty outputColorSpace).
            color_space = ""
            if fmt != "exr" and ident.lower() in ("basecolor", "diffuse", "emissive"):
                color_space = "sRGB"

            jobs.append((target_file, partial(tex.save, outputColorSpace=color_space)))
            sz = tex.getSize()
            pfmt = tex.getPixelFormat()
            exported.append(
                {
                    "node_id": str(out_node.getIdentifier()),
                    "identifier": ident,
                    "path": str(target_file),
                    "size": [int(sz.x), int(sz.y)],
                    "pixel_format": getattr(pfmt, "name", str(pfmt)),
                    "color_space": color_space or "linear_raw",
                }
            )

        _deliver_files(jobs, allow_overwrite)
        for entry in exported:
            entry["bytes"] = Path(entry["path"]).stat().st_size
        return {
            "instance_id": self.instance_id,
            "graph_id": gid,
            "format": fmt,
            "exported_count": len(exported),
            "files": exported,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    def publish_sbsar(self, params: dict[str, Any]) -> dict[str, Any]:
        package_id = params.get("package_id")
        output_path = params.get("output_path")
        expected_revision = params.get("expected_revision")
        conflict_policy = str(params.get("conflict_policy") or "strict")
        compression_mode = str(params.get("compression_mode") or "auto").strip().lower()
        expose_output_size = params.get("expose_output_size")
        expose_random_seed = params.get("expose_random_seed")
        expose_pixel_size = params.get("expose_pixel_size")
        icon_enabled = params.get("icon_enabled")
        allow_overwrite = params.get("allow_overwrite", False)

        if not isinstance(package_id, str) or not package_id:
            raise _invalid("publish_sbsar requires an explicit package_id.")
        if not isinstance(output_path, str) or Path(output_path).suffix.lower() != ".sbsar":
            raise _invalid("publish_sbsar requires an output_path ending with '.sbsar'.")
        if compression_mode not in ("auto", "best", "none"):
            raise _invalid("compression_mode must be 'auto', 'best', or 'none'.")
        if type(allow_overwrite) is not bool:
            raise _invalid("allow_overwrite must be a boolean.")

        pid, pkg = self.handles.resolve_package(package_id)
        if self.handles.needs_review and any(
            self.handles.get_graph_id(g) in self.handles.needs_review
            for g in self.handles.iter_package_graphs(pkg)
        ):
            raise BridgeRPCError(
                ErrorCode.RECOVERY_INCOMPLETE,
                "RECOVERY_INCOMPLETE",
                "Inspect incompletely restored graphs before publishing SBSAR.",
            )

        pkg_rev = compute_package_revision(
            self.instance_id, pid, pkg, self.handles, self.env, self.codec
        )
        verify_expected_revision(
            pkg_rev, expected_revision, conflict_policy=conflict_policy, target_label="package"
        )

        resolved = validate_workspace_path(
            output_path,
            allowed_roots=self.env.get_allowed_roots(),
            allow_overwrite=allow_overwrite,
        )
        if (resolved.suffix.lower() != ".sbsar" or resolved.is_dir()
                or resolved.name.casefold() != Path(output_path).name.casefold()):
            raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid .sbsar target.")
        resolved.parent.mkdir(parents=True, exist_ok=True)

        exporter, comp_enum = self._new_sbsar_exporter(compression_mode)
        applied_options: dict[str, Any] = {"compression_mode": compression_mode}

        if comp_enum is not None and hasattr(exporter, "setCompressionMode"):
            exporter.setCompressionMode(comp_enum)
        if expose_output_size is not None and hasattr(exporter, "setExposeOutputSize"):
            exporter.setExposeOutputSize(bool(expose_output_size))
            applied_options["expose_output_size"] = bool(expose_output_size)
        if expose_random_seed is not None and hasattr(exporter, "setExposeRandomSeed"):
            exporter.setExposeRandomSeed(bool(expose_random_seed))
            applied_options["expose_random_seed"] = bool(expose_random_seed)
        if expose_pixel_size is not None and hasattr(exporter, "setExposePixelSize"):
            exporter.setExposePixelSize(bool(expose_pixel_size))
            applied_options["expose_pixel_size"] = bool(expose_pixel_size)
        if icon_enabled is not None and hasattr(exporter, "setIconEnabled"):
            exporter.setIconEnabled(bool(icon_enabled))
            applied_options["icon_enabled"] = bool(icon_enabled)

        # Collect exposed inputs across package graphs
        cat = self.env.get_property_category()
        exposed_summary: dict[str, list[str]] = {}
        for g in self.handles.iter_package_graphs(pkg):
            g_ident = str(g.getIdentifier()) if hasattr(g, "getIdentifier") else self.handles.get_graph_id(g)
            exposed_summary[g_ident] = [
                str(p.getId())
                for p in _iter_sd_array(g.getProperties(cat.Input))
                if not str(p.getId()).startswith("$")
            ]

        _deliver_files([(resolved, partial(exporter.exportPackageToSBSAR, pkg))], allow_overwrite)
        return {
            "instance_id": self.instance_id,
            "package_id": pid,
            "output_path": str(resolved),
            "bytes": resolved.stat().st_size,
            "options": applied_options,
            "exposed_parameters": exposed_summary,
        }

    def _new_sbsar_exporter(self, compression_mode: str) -> tuple[Any, Any]:
        if hasattr(self.env, "new_sbsar_exporter"):
            return self.env.new_sbsar_exporter(compression_mode)
        try:
            from sd.api.sbs.sdsbsarexporter import SDCompressionMode, SDSBSARExporter
        except ImportError as exc:
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "SDSBSARExporter is unavailable in this Designer build.",
            ) from exc
        mode_map = {
            "auto": SDCompressionMode.Auto,
            "best": SDCompressionMode.Best,
            "none": SDCompressionMode.NoCompression,
        }
        return SDSBSARExporter.sNew(), mode_map[compression_mode]

    # ------------------------------------------------------------------
    # 4. Import Resource, Presets, Thumbnail, Undo/Redo
    # ------------------------------------------------------------------
    def import_resource(self, params: dict[str, Any]) -> dict[str, Any]:
        package_id = params.get("package_id")
        file_path = params.get("file_path")
        kind = str(params.get("kind") or "bitmap").strip().lower()
        embed_method = str(params.get("embed_method") or "linked").strip().lower()
        expected_revision = params.get("expected_revision")
        conflict_policy = str(params.get("conflict_policy") or "strict")

        if not isinstance(package_id, str) or not package_id:
            raise _invalid("import_resource requires an explicit package_id.")
        if kind not in ("bitmap", "svg"):
            raise _invalid("kind must be 'bitmap' or 'svg'.")

        resolved = validate_workspace_path(
            str(file_path or ""),
            allowed_roots=self.env.get_allowed_roots(),
            allow_overwrite=True,
            must_exist=True,
        )
        if not resolved.is_file():
            raise _invalid("Resource must be a regular file.")
        ext = resolved.suffix.lower()
        if kind == "bitmap" and ext not in ALLOWED_BITMAP_EXTS:
            raise _invalid(f"Unsupported bitmap extension '{ext}'. Allowed: {sorted(ALLOWED_BITMAP_EXTS)}")
        if kind == "svg":
            if ext != ".svg":
                raise _invalid("SVG import requires a '.svg' file.")
            _validate_svg(resolved)

        pid, pkg = self.handles.resolve_package(package_id)
        pkg_rev = compute_package_revision(
            self.instance_id, pid, pkg, self.handles, self.env, self.codec
        )
        verify_expected_revision(
            pkg_rev, expected_revision, conflict_policy=conflict_policy, target_label="package"
        )

        embed_enum = _make_embed_method(self.env, embed_method)
        with self.env.undo_group(f"MCP: Import {kind} {resolved.name}"):
            if hasattr(self.env, "import_resource_from_file"):
                res = self.env.import_resource_from_file(pkg, str(resolved), kind, embed_enum)
            elif kind == "bitmap":
                from sd.api.sdresourcebitmap import SDResourceBitmap

                res = SDResourceBitmap.sNewFromFile(pkg, str(resolved), embed_enum)
            else:
                from sd.api.sdresourcesvg import SDResourceSVG

                res = SDResourceSVG.sNewFromFile(pkg, str(resolved), embed_enum)

        if res is None:
            raise BridgeRPCError(
                ErrorCode.INTERNAL_ERROR,
                "INTERNAL_ERROR",
                f"Designer failed to import {kind} from '{resolved}'.",
            )

        new_pkg_rev = compute_package_revision(
            self.instance_id, pid, pkg, self.handles, self.env, self.codec
        )
        return {
            "instance_id": self.instance_id,
            "package_id": pid,
            "kind": kind,
            "embed_method": embed_method,
            "identifier": str(res.getIdentifier()) if hasattr(res, "getIdentifier") else resolved.stem,
            "resource_url": str(res.getUrl()) if hasattr(res, "getUrl") else "",
            "revision": new_pkg_rev,
        }

    def manage_presets(self, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "list").strip().lower()
        if action not in ("list", "create", "delete"):
            raise _invalid("action must be 'list', 'create', or 'delete'.")

        if action == "list":
            gid, graph = self.handles.resolve_graph(params.get("graph_id"))
            if not hasattr(graph, "getPresets"):
                raise BridgeRPCError(
                    ErrorCode.UNSUPPORTED_CAPABILITY,
                    "UNSUPPORTED_CAPABILITY",
                    "Host Designer does not expose SDSBSCompGraph.getPresets().",
                )
            presets = []
            rev = compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec, presets_out=presets)
            return {
                "instance_id": self.instance_id,
                "graph_id": gid,
                "revision": rev,
                "presets": presets,
            }

        label = params.get("label")
        if not isinstance(label, str) or not label.strip():
            raise _invalid(f"manage_presets action='{action}' requires non-empty 'label'.")
        clean_label = label.strip()

        gid, graph, before = self.nodes._target(params)
        if not hasattr(graph, "newPreset") or not hasattr(graph, "deletePreset"):
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "Host Designer does not support graph preset creation/deletion.",
            )

        if action == "create":
            inputs = params.get("inputs", {})
            if not isinstance(inputs, dict):
                raise _invalid("Preset 'inputs' must be an object mapping exposed input ID -> value.")
            if hasattr(graph, "getPreset") and graph.getPreset(clean_label) is not None:
                raise _invalid(f"Preset '{clean_label}' already exists on graph '{gid}'; refusing to overwrite.")

            cat = self.env.get_property_category()
            # Pre-validate every input ID against graph inputs
            resolved_inputs: list[tuple[str, Any]] = []
            for input_id, raw_val in inputs.items():
                gprop = graph.getPropertyFromId(str(input_id), cat.Input)
                if gprop is None:
                    raise BridgeRPCError(
                        ErrorCode.PROPERTY_NOT_FOUND,
                        "PROPERTY_NOT_FOUND",
                        f"Exposed graph input '{input_id}' not found on graph '{gid}'.",
                    )
                resolved_inputs.append((str(input_id), self.codec.json_to_sd_value(gprop, raw_val)))

            with self.nodes._edit(f"MCP: Create Preset {clean_label}", gid, graph, before) as inverse:
                preset = graph.newPreset(clean_label)
                inverse.append(partial(graph.deletePreset, clean_label))
                for input_id, sd_val in resolved_inputs:
                    preset.addInput(input_id, sd_val)

            return self.nodes._result(gid, graph, action="create", label=clean_label, input_count=len(resolved_inputs))

        # delete
        if hasattr(graph, "getPreset") and graph.getPreset(clean_label) is None:
            raise BridgeRPCError(
                ErrorCode.STALE_TARGET,
                "STALE_TARGET",
                f"Preset '{clean_label}' not found on graph '{gid}'.",
            )
        with self.nodes._edit(f"MCP: Delete Preset {clean_label}", gid, graph, before):
            graph.deletePreset(clean_label)
        return self.nodes._result(gid, graph, action="delete", label=clean_label)

    def generate_thumbnail(self, params: dict[str, Any]) -> dict[str, Any]:
        """Trigger or poll asynchronous graph thumbnail generation without blocking the main thread."""
        gid, graph, _ = self.nodes._target(params)
        existing = self._active_thumb_generators.get(gid)
        if existing is not None:
            if existing.isFinished():
                err = existing.getLastError()
                self._active_thumb_generators.pop(gid, None)
                return {
                    "instance_id": self.instance_id,
                    "graph_id": gid,
                    "status": "failed" if err else "finished",
                    "error": err,
                }
            return {"instance_id": self.instance_id, "graph_id": gid, "status": "running"}

        if hasattr(self.env, "new_thumbnail_generator"):
            gen = self.env.new_thumbnail_generator()
        else:
            from sd.api.sbs.sdsbsgraphthumbnailgenerator import SDSBSGraphThumbnailGenerator

            gen = SDSBSGraphThumbnailGenerator.sNew()

        gen.generateThumbnail(graph)
        if gen.isFinished():
            err = gen.getLastError()
            return {
                "instance_id": self.instance_id,
                "graph_id": gid,
                "status": "failed" if err else "finished",
                "error": err,
            }
        self._active_thumb_generators[gid] = gen
        return {"instance_id": self.instance_id, "graph_id": gid, "status": "running"}

    def undo_redo(self, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "").strip().lower()
        steps = params.get("steps", 1)
        confirm = params.get("confirm_user_consent", False)
        if action not in ("undo", "redo"):
            raise _invalid("action must be 'undo' or 'redo'.")
        if type(steps) is not int or not 1 <= steps <= 10:
            raise _invalid("steps must be an integer between 1 and 10.")
        if confirm is not True:
            raise BridgeRPCError(
                ErrorCode.PERMISSION_DENIED,
                "PERMISSION_DENIED",
                "undo_redo requires explicit confirm_user_consent=true after verifying target history item.",
            )

        caps = self.env.probe_capabilities()
        if caps.get("undo_redo_action") != "supported":
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "Programmatic undo/redo is not enabled on this Designer host; use Ctrl+Z / Ctrl+Y in Designer.",
                data={"capability": "undo_redo_action", "status": caps.get("undo_redo_action")},
            )

        if not hasattr(self.env, "perform_undo_redo"):
            raise BridgeRPCError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "UNSUPPORTED_CAPABILITY",
                "Host adapter does not implement verified undo/redo execution.",
            )
        self.env.perform_undo_redo(action, steps)
        return {"instance_id": self.instance_id, "action": action, "steps": steps, "executed": True}
