from __future__ import annotations

from typing import Any, Literal, Optional

from mcp.types import CallToolResult

from ..config import ServerConfig
from ..protocol import BridgeRPCError, ErrorCode
from ..rpc_client import BridgeClientManager
from ..sat import SATBackend
from .common import ensure_operation_id, error_result, ok_result, run_bridge_tool


def register_publishing_tools(
    mcp: Any,
    client: BridgeClientManager,
    config: Optional[ServerConfig] = None,
) -> None:
    @mcp.tool()
    def sd_save_package(
        package_id: str,
        expected_revision: str,
        mode: Literal["save", "save_as", "copy"] = "save",
        file_path: Optional[str] = None,
        allow_overwrite: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Save, save-as, or save a copy of an open .sbs package within allowed workspace roots.

        Disk write operation. Use mode='save_as' for new unsaved packages. mode='copy' keeps
        the original package as the active editing target. Refuses overwriting existing files
        unless allow_overwrite=true. Requires package expected_revision from sd_list_packages.
        """
        op_id = ensure_operation_id(operation_id, "save_pkg")
        payload: dict[str, Any] = {
            "package_id": package_id,
            "mode": mode,
            "expected_revision": expected_revision,
            "allow_overwrite": allow_overwrite,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
        }
        if file_path is not None:
            payload["file_path"] = file_path
        return run_bridge_tool(
            lambda: client.call("workspace.save_package", payload, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_export_bitmaps(
        output_dir: str,
        graph_id: Optional[str] = None,
        format: Literal["png", "tga", "exr", "tif"] = "png",
        resolution: int = 2048,
        channels: Optional[list[str]] = None,
        allow_overwrite: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> CallToolResult:
        """Compute and export graph output textures as bitmaps (PNG, TGA, EXR, TIF) within allowed workspace roots.

        Resolution caps compute size without resizing the graph. Every selected output must be available.
        Saves data maps and EXR linearly (no display gamma transform),
        reports actual pixel format/dimensions, and refuses overwriting existing files unless allow_overwrite=true.
        """
        op_id = ensure_operation_id(operation_id, "export_bmp")
        payload: dict[str, Any] = {
            "output_dir": output_dir,
            "format": format,
            "resolution": resolution,
            "allow_overwrite": allow_overwrite,
            "operation_id": op_id,
        }
        if graph_id is not None:
            payload["graph_id"] = graph_id
        if channels is not None:
            payload["channels"] = channels
        return run_bridge_tool(
            lambda: client.call("export.bitmaps", payload, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_publish_sbsar(
        package_id: str,
        output_path: str,
        expected_revision: str,
        compression_mode: Literal["auto", "best", "none"] = "auto",
        expose_output_size: Optional[bool] = None,
        expose_random_seed: Optional[bool] = None,
        expose_pixel_size: Optional[bool] = None,
        icon_enabled: Optional[bool] = None,
        allow_overwrite: bool = False,
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        conflict_policy: str = "strict",
    ) -> CallToolResult:
        """Compile and publish an open .sbs package to a runtime .sbsar Substance Archive.

        Disk write operation via SDSBSARExporter.sNew(). Requires package expected_revision,
        '.sbsar' path inside allowed workspace roots, and verifies output + exposed parameters.
        """
        op_id = ensure_operation_id(operation_id, "publish_sbsar")
        payload: dict[str, Any] = {
            "package_id": package_id,
            "output_path": output_path,
            "expected_revision": expected_revision,
            "compression_mode": compression_mode,
            "allow_overwrite": allow_overwrite,
            "conflict_policy": conflict_policy,
            "operation_id": op_id,
        }
        for key, val in (
            ("expose_output_size", expose_output_size),
            ("expose_random_seed", expose_random_seed),
            ("expose_pixel_size", expose_pixel_size),
            ("icon_enabled", icon_enabled),
        ):
            if val is not None:
                payload[key] = val
        return run_bridge_tool(
            lambda: client.call("export.publish_sbsar", payload, instance_id=instance_id)
        )

    @mcp.tool()
    def sd_sat_batch_render(
        action: Literal["probe", "cook", "render"] = "probe",
        sbs_path: Optional[str] = None,
        sbsar_path: Optional[str] = None,
        output_dir: Optional[str] = None,
        output_name: Optional[str] = None,
        format: Literal["png", "tga", "exr", "tif", "jpg", "webp"] = "png",
        output_size_log2: int = 10,
        variants: Optional[list[dict[str, Any]]] = None,
        allow_overwrite: bool = False,
        timeout_sec: float = 120.0,
    ) -> CallToolResult:
        """Run Substance Automation Toolkit (SAT) headless CLI tools (`sbscooker` / `sbsrender`) on saved files.

        Works even when Substance 3D Designer GUI is closed. Strictly operates on saved disk files
        inside allowed workspace roots. timeout_sec is one budget for the entire batch (max 600s).
        Use distinct variant names and set resolution/seed via output_size_log2 and randomseed.
        - action='probe': check whether `sbscooker` and `sbsrender` are installed (via SD_MCP_SAT_DIR or PATH).
        - action='cook': compile a saved `.sbs` file into `.sbsar` via `sbscooker`.
        - action='render': batch-render parameter/seed variants of a saved `.sbsar` via `sbsrender`.
        """
        roots = config.allowed_roots if config is not None else ServerConfig.from_env().allowed_roots
        backend = SATBackend(allowed_roots=roots)
        try:
            if action == "probe":
                return ok_result(backend.probe())
            if action == "cook":
                if not sbs_path or not output_dir:
                    raise BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "INVALID_PARAMS",
                        "action='cook' requires both sbs_path and output_dir.",
                    )
                return ok_result(
                    backend.cook_sbs_to_sbsar(
                        sbs_path=sbs_path,
                        output_dir=output_dir,
                        output_name=output_name,
                        allow_overwrite=allow_overwrite,
                        timeout_sec=timeout_sec,
                    )
                )
            if action == "render":
                if not sbsar_path or not output_dir:
                    raise BridgeRPCError(
                        ErrorCode.INVALID_PARAMS,
                        "INVALID_PARAMS",
                        "action='render' requires both sbsar_path and output_dir.",
                    )
                return ok_result(
                    backend.render_sbsar_variants(
                        sbsar_path=sbsar_path,
                        output_dir=output_dir,
                        format=format,
                        output_size_log2=output_size_log2,
                        variants=variants,
                        allow_overwrite=allow_overwrite,
                        timeout_sec=timeout_sec,
                    )
                )
            raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", f"Unknown SAT action: {action!r}")
        except BridgeRPCError as err:
            return error_result(err)
