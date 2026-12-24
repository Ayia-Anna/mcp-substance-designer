from __future__ import annotations

from typing import Any, Literal, Optional

from mcp.types import CallToolResult

from ..config import ServerConfig
from ..protocol import BridgeRPCError, ErrorCode
from ..rpc_client import BridgeClientManager
from ..vision import (
    build_contact_sheet_png,
    load_and_analyze_npy_handoff,
    load_captured_viewport_image,
    load_preview_image_and_stats,
    load_preview_pil_and_cleanup,
)
from .common import error_result, image_and_text_result, ok_result, run_bridge_tool


def register_vision_tools(
    mcp: Any,
    client: BridgeClientManager,
    config: ServerConfig,
) -> None:
    @mcp.tool()
    def sd_compute_graph(
        graph_id: Optional[str] = None,
        max_preview_size: int = 1024,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Synchronously compute graph outputs within the specified resolution budget.

        Note: SDSBSCompGraph.compute() updates graph outputs synchronously; it does not
        guarantee UI viewport refresh.
        """
        params: dict[str, Any] = {"max_preview_size": max_preview_size}
        if graph_id is not None:
            params["graph_id"] = graph_id
        return run_bridge_tool(lambda: client.call("graph.compute", params, instance_id=instance_id))

    @mcp.tool()
    def sd_preview_node(
        node_id: str,
        graph_id: Optional[str] = None,
        output_pin: Optional[str] = None,
        preview_size: Optional[int] = None,
        max_compute_size: int = 2048,
        include_stats: bool = True,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Evaluate a node's output pin and return a resized PNG image plus approximate PNG statistics.

        Uses 3-tier evaluation: direct compute read -> isolated copy probe output (without mutating
        the user graph or history) -> PREVIEW_UNAVAILABLE error. Cleans up private temporary files.
        """
        params: dict[str, Any] = {
            "node_id": node_id,
            "max_compute_size": max_compute_size,
        }
        if graph_id is not None:
            params["graph_id"] = graph_id
        if output_pin is not None:
            params["output_pin"] = output_pin

        try:
            export_info = client.call(
                "preview.export_node_texture",
                params,
                instance_id=instance_id,
            )
            eff_instance_id = str(export_info["instance_id"])
            rel_path = str(export_info["relative_path"])
            eff_preview_size = preview_size if preview_size is not None else config.preview_size

            b64_png, img_meta = load_preview_image_and_stats(
                state_dir=config.state_dir,
                instance_id=eff_instance_id,
                relative_path=rel_path,
                preview_size=eff_preview_size,
                include_stats=include_stats,
            )

            summary = {
                "ok": True,
                "instance_id": eff_instance_id,
                "graph_id": export_info.get("graph_id"),
                "node_id": export_info.get("node_id"),
                "output_pin": export_info.get("output_pin"),
                "revision": export_info.get("revision"),
                "evaluation_mode": export_info.get("evaluation_mode"),
                "original_size": export_info.get("original_size"),
                "pixel_format": export_info.get("pixel_format"),
                "color_space": export_info.get("color_space"),
                **img_meta,
            }
            return image_and_text_result(b64_png, summary)
        except BridgeRPCError as err:
            return error_result(err)
        except Exception as exc:
            return error_result(
                BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"Failed to load preview image: {exc}",
                )
            )

    @mcp.tool()
    def sd_preview_contact_sheet(
        node_ids: list[str],
        graph_id: Optional[str] = None,
        tile_size: int = 384,
        max_compute_size: int = 2048,
        labels: Optional[dict[str, str]] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Render multiple node outputs (e.g. BaseColor, Normal, Roughness, Height) into one labeled grid PNG.

        Saves multimodal tokens compared to calling sd_preview_node separately for each channel.
        """
        if not node_ids or len(node_ids) > 9:
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "node_ids must contain 1 to 9 node IDs for contact sheet rendering.",
                )
            )

        label_map = labels or {}
        tiles = []
        tile_meta: list[dict[str, Any]] = []
        eff_instance_id: Optional[str] = None
        eff_graph_id: Optional[str] = graph_id
        latest_revision: Optional[str] = None

        try:
            for nid in node_ids:
                params: dict[str, Any] = {
                    "node_id": str(nid),
                    "max_compute_size": max_compute_size,
                }
                if eff_graph_id is not None:
                    params["graph_id"] = eff_graph_id
                export_info = client.call(
                    "preview.export_node_texture",
                    params,
                    instance_id=eff_instance_id or instance_id,
                )
                eff_instance_id = str(export_info["instance_id"])
                eff_graph_id = str(export_info.get("graph_id") or eff_graph_id or "")
                revision = str(export_info.get("revision") or "")
                im = load_preview_pil_and_cleanup(
                    state_dir=config.state_dir,
                    instance_id=eff_instance_id,
                    relative_path=str(export_info["relative_path"]),
                )
                if latest_revision is not None and revision != latest_revision:
                    im.close()
                    raise BridgeRPCError(
                        ErrorCode.STALE_TARGET,
                        "STALE_TARGET",
                        "Graph changed during contact sheet rendering. Retry the entire sheet.",
                    )
                latest_revision = revision
                # Keep at most one full-resolution image resident.
                bound = max(128, min(768, tile_size))
                im.thumbnail((bound, bound))
                lbl = label_map.get(str(nid)) or f"{nid} ({export_info.get('output_pin', 'out')})"
                tiles.append((lbl, im))
                tile_meta.append(
                    {
                        "node_id": str(nid),
                        "label": lbl,
                        "evaluation_mode": export_info.get("evaluation_mode"),
                        "original_size": export_info.get("original_size"),
                    }
                )

            b64_png, sheet_meta = build_contact_sheet_png(tiles, tile_size=tile_size)
            summary = {
                "ok": True,
                "instance_id": eff_instance_id,
                "graph_id": eff_graph_id,
                "revision": latest_revision,
                **sheet_meta,
                "tile_details": tile_meta,
            }
            return image_and_text_result(b64_png, summary)
        except BridgeRPCError as err:
            return error_result(err)
        except Exception as exc:
            return error_result(
                BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"Failed to build contact sheet: {exc}",
                )
            )

    @mcp.tool()
    def sd_analyze_texture(
        node_id: str,
        checks: list[Literal["histogram", "tiling", "normal", "pbr_range"]],
        graph_id: Optional[str] = None,
        output_pin: Optional[str] = None,
        max_compute_size: int = 2048,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Run full-precision quantitative texture QA (histogram, tiling seam, normal validity, PBR range) via NPY v1.0 handoff.

        Never silently downgrades to display PNG. Rejects unsupported pixel formats with UNSUPPORTED_CAPABILITY
        and cleans up temporary NPY files immediately after analysis.
        """
        if not checks:
            return error_result(
                BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", "checks must be a non-empty list.")
            )
        params: dict[str, Any] = {
            "node_id": node_id,
            "max_compute_size": max_compute_size,
        }
        if graph_id is not None:
            params["graph_id"] = graph_id
        if output_pin is not None:
            params["output_pin"] = output_pin

        try:
            export_info = client.call(
                "preview.export_node_npy",
                params,
                instance_id=instance_id,
            )
            eff_instance_id = str(export_info["instance_id"])
            report = load_and_analyze_npy_handoff(
                state_dir=config.state_dir,
                instance_id=eff_instance_id,
                relative_path=str(export_info["relative_path"]),
                checks=list(checks),
                expected_shape=export_info.get("shape"),
                channel_order=export_info.get("channel_order"),
                pixel_format=str(export_info.get("pixel_format", "unknown")),
                color_space=str(export_info.get("color_space", "raw_linear_data")),
            )
            report.update(
                {
                    "ok": True,
                    "instance_id": eff_instance_id,
                    "graph_id": export_info.get("graph_id"),
                    "node_id": export_info.get("node_id"),
                    "output_pin": export_info.get("output_pin"),
                    "revision": export_info.get("revision"),
                    "evaluation_mode": export_info.get("evaluation_mode"),
                }
            )
            return ok_result(report)
        except BridgeRPCError as err:
            return error_result(err)
        except Exception as exc:
            return error_result(
                BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"Failed to analyze NPY texture: {exc}",
                )
            )

    @mcp.tool()
    def sd_capture_viewport(
        target: Literal["3d_view", "2d_view", "graph_view", "main_window"] = "3d_view",
        max_width: int = 1024,
        allow_screen_grab: bool = False,
        fallback_contact_sheet: bool = True,
        graph_id: Optional[str] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Capture Designer's 3D View, 2D View, Graph View, or Main Window as PNG ImageContent.

        Screen-level grabbing (QScreen.grabWindow) is disabled by default for privacy. When the
        target widget is unavailable, minimized or returns a blank 3D frame and fallback_contact_sheet=True, automatically
        returns a labeled PBR contact sheet with capture_fallback_reason noted.
        """
        try:
            cap_info = client.call(
                "preview.capture_viewport",
                {"target": target, "allow_screen_grab": allow_screen_grab},
                instance_id=instance_id,
            )
            eff_iid = str(cap_info["instance_id"])
            b64_png, img_meta = load_captured_viewport_image(
                state_dir=config.state_dir,
                instance_id=eff_iid,
                relative_path=str(cap_info["relative_path"]),
                reject_blank_3d=target == "3d_view",
                max_width=max_width,
            )
            return image_and_text_result(
                b64_png,
                {
                    "ok": True,
                    "instance_id": eff_iid,
                    "target": target,
                    "capture_method": cap_info.get("capture_method"),
                    "fallback_used": False,
                    **img_meta,
                },
            )
        except BridgeRPCError as err:
            if err.error_type == "PREVIEW_UNAVAILABLE" and fallback_contact_sheet:
                try:
                    summary = client.call(
                        "workspace.get_graph_summary",
                        {"graph_id": graph_id} if graph_id else {},
                        instance_id=instance_id,
                    )
                    outputs = summary.get("outputs") or []
                    if outputs:
                        out_ids = [str(o["node_id"]) for o in outputs[:4]]
                        lbl_map = {
                            str(o["node_id"]): str(o.get("identifier") or o["node_id"])
                            for o in outputs[:4]
                        }
                        tiles = []
                        eff_iid = str(summary.get("instance_id") or instance_id or "")
                        gid = str(summary.get("graph_id") or graph_id or "")
                        for nid in out_ids:
                            pinfo = client.call(
                                "preview.export_node_texture",
                                {"graph_id": gid, "node_id": nid},
                                instance_id=eff_iid or instance_id,
                            )
                            eff_iid = str(pinfo["instance_id"])
                            im = load_preview_pil_and_cleanup(
                                state_dir=config.state_dir,
                                instance_id=eff_iid,
                                relative_path=str(pinfo["relative_path"]),
                            )
                            tiles.append((lbl_map[nid], im))
                        b64_png, sheet_meta = build_contact_sheet_png(
                            tiles, tile_size=min(384, max(128, max_width // 2))
                        )
                        return image_and_text_result(
                            b64_png,
                            {
                                "ok": True,
                                "instance_id": eff_iid,
                                "graph_id": gid,
                                "target": target,
                                "fallback_used": True,
                                "capture_fallback_reason": err.message,
                                **sheet_meta,
                            },
                        )
                except Exception:
                    pass
            return error_result(err)
