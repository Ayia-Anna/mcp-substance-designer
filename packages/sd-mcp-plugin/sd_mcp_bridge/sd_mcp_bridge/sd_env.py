from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from .protocol import BridgeRPCError, ErrorCode
from .qt_compat import QT_BINDING_NAME
from .sdk_errors import SDK_ERRORS


def connection_endpoints(conn):
    """Designer 15.1 can return the destination via getOutputProperty on incoming edges."""
    a, b = conn.getOutputProperty(), conn.getInputProperty()
    src, dst = conn.getOutputPropertyNode(), conn.getInputPropertyNode()
    if a.getCategory().name == "Input":
        a, b, src, dst = b, a, dst, src
    return src, str(a.getId()), dst, str(b.getId())


def get_allowed_roots() -> list[Path]:
    raw = os.environ.get("SD_MCP_ALLOWED_ROOTS", "").strip()
    if raw:
        parts = [p.strip() for p in raw.split(os.pathsep) if p.strip()]
        return [Path(p).expanduser().resolve() for p in parts]
    # Designer's working directory may be the installation folder.
    return [(Path.home() / "Documents" / "SubstanceDesignerMCP").resolve()]


def parent_size(graph):
    size = graph.getDefaultParentSize()
    if size is None:
        raise BridgeRPCError(ErrorCode.COMPUTE_FAILED, "COMPUTE_FAILED", "Unknown graph parent size")
    return int(size.x), int(size.y)


def check_compute_budget(graph, limit, env, codec):
    width, height = parent_size(graph)
    if not 1 <= limit <= 4096 or not (0 < width <= limit and 0 < height <= limit):
        raise BridgeRPCError(
            ErrorCode.COMPUTE_FAILED,
            "COMPUTE_FAILED",
            f"Graph parent size {width}x{height} exceeds budget {limit}",
            data={"estimated_size": [width, height], "limit": limit},
        )
    # A small parent does not cap nodes set to an absolute resolution.
    category = env.get_property_category().Input
    for node in graph.getNodes():
        prop = node.getPropertyFromId("$outputsize", category)
        if prop is None:
            continue
        if prop.isFunctionOnly() or node.getPropertyGraph(prop) is not None:
            raise BridgeRPCError(
                ErrorCode.COMPUTE_FAILED, "COMPUTE_FAILED", "Cannot verify function-controlled output size"
            )
        mode = node.getPropertyInheritanceMethod(prop).name
        pair = codec.sd_value_to_json(node.getPropertyValue(prop))
        if not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int for v in pair):
            raise BridgeRPCError(ErrorCode.COMPUTE_FAILED, "COMPUTE_FAILED", "Unknown node output size")
        if mode == "Absolute":
            safe = all(0 <= v <= 12 and 2**v <= limit for v in pair)
        elif mode == "RelativeToParent":
            safe = all(
                -16 <= v <= 12 and axis * 2**v <= limit for axis, v in zip((width, height), pair, strict=True)
            )
        else:
            # Without an evaluated upstream size, only non-expanding offsets are safe.
            safe = mode == "RelativeToInput" and all(-16 <= v <= 0 for v in pair)
        if not safe:
            raise BridgeRPCError(
                ErrorCode.COMPUTE_FAILED,
                "COMPUTE_FAILED",
                f"Cannot verify node {node.getIdentifier()} within budget {limit}",
            )


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_workspace_path(
    raw_path: str,
    *,
    allowed_roots: Optional[list[Path]] = None,
    allow_overwrite: bool = False,
    must_exist: bool = False,
) -> Path:
    """Resolve symlinks/junctions and verify path stays within allowed roots."""
    if not raw_path or not isinstance(raw_path, str):
        raise BridgeRPCError(
            ErrorCode.INVALID_PARAMS,
            "INVALID_PARAMS",
            "File path must be a non-empty string.",
        )

    candidate = Path(raw_path).expanduser()
    roots = allowed_roots if allowed_roots is not None else get_allowed_roots()
    if not candidate.is_absolute() and roots:
        candidate = roots[0] / candidate
    if os.name == "nt" and any(":" in component for component in candidate.parts[1:]):
        raise BridgeRPCError(ErrorCode.PERMISSION_DENIED, "PERMISSION_DENIED", "Invalid Windows file name")
    resolved = candidate.resolve(strict=False)
    if not any(_is_within(resolved, root) for root in roots):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Path '{raw_path}' resolves outside allowed workspace roots.",
            data={
                "resolved_path": str(resolved),
                "allowed_roots": [str(r) for r in roots],
            },
        )

    # Also ensure parent directory realpath is inside allowed roots (blocks junction escape).
    parent_resolved = resolved.parent.resolve(strict=False)
    if not any(_is_within(parent_resolved, root) for root in roots):
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Parent directory of '{raw_path}' resolves outside allowed workspace roots.",
        )

    if must_exist and not resolved.exists():
        raise BridgeRPCError(
            ErrorCode.INVALID_PARAMS,
            "INVALID_PARAMS",
            f"File does not exist: '{resolved}'",
        )

    if not allow_overwrite and resolved.exists():
        raise BridgeRPCError(
            ErrorCode.PERMISSION_DENIED,
            "PERMISSION_DENIED",
            f"Refusing to overwrite existing file '{resolved}' (pass allow_overwrite=true to replace).",
        )

    return resolved


class SDEnv:
    """Runtime adapter over Substance Designer's `sd` module.

    Lazily binds `sd.api` types so the plugin stays zero-dependency and can be
    fully tested outside Designer with a fake `SDEnv`.
    """

    def __init__(self, sd_module: Any = None, allowed_roots: Optional[list[Path]] = None) -> None:
        self._sd = sd_module
        self._allowed_roots = allowed_roots

    @property
    def sd(self) -> Any:
        if self._sd is None:
            import sd as _sd

            self._sd = _sd
        return self._sd

    def get_allowed_roots(self) -> list[Path]:
        return self._allowed_roots if self._allowed_roots is not None else get_allowed_roots()

    def get_app(self) -> Any:
        return self.sd.getContext().getSDApplication()

    def get_package_mgr(self) -> Any:
        return self.get_app().getPackageMgr()

    def get_ui_mgr(self) -> Any:
        app = self.get_app()
        if hasattr(app, "getQtForPythonUIMgr"):
            try:
                mgr = app.getQtForPythonUIMgr()
                if mgr is not None:
                    return mgr
            except SDK_ERRORS:
                pass
        return app.getUIMgr() if hasattr(app, "getUIMgr") else None

    def get_designer_version(self) -> str:
        try:
            return str(self.get_app().getVersion())
        except SDK_ERRORS:
            return "unknown"

    def get_qt_binding(self) -> str:
        return QT_BINDING_NAME

    def probe_capabilities(self) -> dict[str, str]:
        """Runtime capability matrix using 'supported' | 'unsupported' | 'unverified'."""
        ui_mgr = self.get_ui_mgr()
        app = self.get_app()
        pkg_mgr = self.get_package_mgr()

        def _has(obj: Any, attr: str) -> str:
            if obj is None:
                return "unsupported"
            return "supported" if hasattr(obj, attr) else "unsupported"

        def _can_import(mod_path: str, symbol: str) -> str:
            try:
                mod = __import__(mod_path, fromlist=[symbol])
                return "supported" if hasattr(mod, symbol) else "unsupported"
            except SDK_ERRORS:
                return "unsupported"

        raw_ui = app.getUIMgr() if hasattr(app, "getUIMgr") else ui_mgr
        return {
            "open_resource_in_editor": _has(raw_ui, "openResourceInEditor"),
            "focus_graph_node": _has(raw_ui, "focusGraphNode"),
            "graph_node_bbox": _has(raw_ui, "getGraphNodeBBox"),
            "selection_query": _has(ui_mgr, "getCurrentGraphSelectedNodes"),
            "save_copy_of_package": _has(pkg_mgr, "saveCopyOfPackageAs"),
            "sbsar_export": _can_import("sd.api.sbs.sdsbsarexporter", "SDSBSARExporter"),
            "preset_management": _can_import("sd.api.sbs.sdsbscompgraphpreset", "SDSBSCompGraphPreset"),
            "texture_pixel_buffer": _can_import("sd.api.sdtexture", "SDTexture"),
            # Runtime GUI behavior cannot be guaranteed until executed in live Designer.
            "isolated_node_preview": "unverified",
            "viewport_capture": "unverified",
            "undo_redo_action": "unsupported",
        }

    def get_property_category(self) -> Any:
        from sd.api.sdproperty import SDPropertyCategory

        return SDPropertyCategory

    def get_inheritance_enum(self) -> Any:
        from sd.api.sdproperty import SDPropertyInheritanceMethod

        return SDPropertyInheritanceMethod

    def new_comp_graph(self, package: Any) -> Any:
        from sd.api.sbs.sdsbscompgraph import SDSBSCompGraph

        return SDSBSCompGraph.sNew(package)

    def is_comp_graph(self, resource: Any) -> bool:
        try:
            from sd.api.sbs.sdsbscompgraph import SDSBSCompGraph

            return isinstance(resource, SDSBSCompGraph)
        except SDK_ERRORS:
            return hasattr(resource, "getNodes") and hasattr(resource, "compute")

    def make_float2(self, x: float, y: float) -> Any:
        from sd.api.sdbasetypes import float2

        return float2(float(x), float(y))

    def make_int2(self, x: int, y: int) -> Any:
        from sd.api.sdbasetypes import int2

        return int2(int(x), int(y))

    def get_default_resources_dir(self) -> Optional[Path]:
        try:
            from sd.api.sdapplication import SDApplicationPath

            p = self.get_app().getPath(SDApplicationPath.DefaultResourcesDir)
            return Path(p) if p else None
        except SDK_ERRORS:
            return None

    @contextmanager
    def undo_group(self, label: str) -> Iterator[None]:
        try:
            from sd.api.sdhistoryutils import SDHistoryUtils

        except ImportError:
            yield
            return
        with SDHistoryUtils.UndoGroup(label):
            yield
