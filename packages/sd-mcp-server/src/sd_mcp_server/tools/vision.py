from __future__ import annotations

from typing import Any, Literal, Optional

import numpy as np
from PIL import Image, ImageDraw
from ..vision import lookdev
from ..vision.batch import request_review_batch, view_options
from ..knowledge import hints
from ..vision.evidence import collect

from mcp.types import CallToolResult

from ..config import ServerConfig
from ..protocol import BridgeRPCError, ErrorCode
from ..rpc_client import BridgeClientManager
from ..vision.analyze import _check_tiling
from ..vision.cube import load_material_maps, shade_cube
from ..vision import (
    build_contact_sheet_png,
    load_and_analyze_npy_handoff,
    load_captured_viewport_image,
    load_preview_image_and_stats,
    load_preview_pil_and_cleanup,
)
from .common import error_result, image_and_text_result, ok_result, run_bridge_tool


# Strong displacement causes black self-shading speckles on high-frequency height maps.
_DEFAULT_DISPLACEMENT = 0.001

_PRESETS = {
    "front": {},
    "grazing": {"camera_xy": [0.58, 0.55], "distance": 2.3, "sun_xy": [0.3, 0.45]},
    "closeup": {"distance": 1.3},
    "tiling": {"tiling": 3.0},
    "sphere": {"mesh": "sphere", "distance": 2.5},
    "cylinder": {"mesh": "cylinder", "distance": 2.5},
    "cube": {},
    "soft": {"camera_xy": [0.44, 0.54], "distance": 2.3, "sun_intensity": 0.0},
    "rim": {
        "mesh": "sphere",
        "distance": 2.5,
        "sun_xy": [0.77, 0.38],
        "sky_intensity": 0.3,
    },
}
Lighting = Literal["auto", "studio", "physical_sky", "graph"]
ViewName = Literal[
    "front",
    "grazing",
    "closeup",
    "tiling",
    "sphere",
    "cylinder",
    "cube",
    "soft",
    "rim",
    "basecolor",
    "normal",
    "roughness",
    "metallic",
    "height",
    "ambientocclusion",
]
_DEFAULT_VIEWS = (
    "front",
    "grazing",
    "closeup",
    "tiling",
    "sphere",
    "cube",
    "basecolor",
    "normal",
    "roughness",
)
_CUBE_MAPS = {"basecolor", "normal", "roughness", "metallic", "ambientocclusion"}


def _check_lighting(info, requested):
    actual = info.get("environment")
    if (requested == "auto" and actual not in ("studio", "graph")) or (
        requested != "auto" and actual != requested
    ):
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            "Lighting mismatch. Load sd_mcp_bridge 0.4.2+ for studio lighting or select physical_sky.",
        )


def _map_tile(maps, name, size):
    if name in maps:
        tile = maps[name].copy()
        tile.thumbnail((size, size), Image.Resampling.LANCZOS)
        return tile
    tile = Image.new("RGBA", (size, size), (36, 38, 44, 255))
    ImageDraw.Draw(tile).text(
        (size // 2, size // 2), "Not connected", anchor="mm", fill="white"
    )
    return tile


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
        return run_bridge_tool(
            lambda: client.call("graph.compute", params, instance_id=instance_id)
        )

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
            eff_preview_size = (
                preview_size if preview_size is not None else config.preview_size
            )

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
                lbl = (
                    label_map.get(str(nid))
                    or f"{nid} ({export_info.get('output_pin', 'out')})"
                )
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
        checks: list[Literal["histogram", "tiling", "normal", "pbr_range", "opening", "opening_tiled"]],
        graph_id: Optional[str] = None,
        output_pin: Optional[str] = None,
        max_compute_size: int = 2048,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Run full-precision texture QA (histogram, tiling seam, normal validity, PBR range) via NPY v1.0 handoff.

        Use opening on a linear single-channel mask (white opens), or opening_tiled
        for periodic edges on both axes. Inspect the broadest filled squares at three
        thresholds. Do not use a height, partition guide or shaded image for this check.

        Never silently downgrades to display PNG. Rejects unsupported pixel formats with UNSUPPORTED_CAPABILITY
        and cleans up temporary NPY files immediately after analysis.
        """
        if not checks:
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "checks must be a non-empty list.",
                )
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
            return ok_result(hints.texture(report))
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
    def sd_plan_material_review(
        graph_id: str,
        profile: Literal["auto", "quick", "standard"] = "auto",
        target: Literal["generic"] = "generic",
        lighting: Lighting = "auto",
        controls: Optional[dict[str, Any]] = None,
        displacement: float = _DEFAULT_DISPLACEMENT,
        instance_id: Optional[str] = None,
        expected_effects: Optional[
            list[Literal["metallic", "anisotropy", "sss", "normal", "emissive"]]
        ] = None,
    ) -> CallToolResult:
        """Plan LookDev pages without rendering. Pass expected_effects only for intended effects to diagnose missing inputs. Quick skips numeric exports. Requires bridge 0.5.0."""

        def plan():
            if not graph_id.strip() or not 0 <= displacement <= 0.5:
                lookdev.invalid("Invalid graph or displacement")
            snapshot = lookdev.snapshot_for(client, graph_id, instance_id)
            report = lookdev.describe(snapshot, controls or {}, lighting, displacement)
            if profile != "quick":
                report["regions"], _ = collect(
                    client, config.state_dir, snapshot, report["channels"]
                )
            lookdev.pages_for(report)
            priority = "quick" if profile == "quick" else "overview"
            report.update(
                profile=profile,
                target=target,
                recommended=priority
                if priority in report["pages"]
                else next(iter(report["pages"]), None),
            )
            return hints.review(report, expected_effects or ())

        return run_bridge_tool(plan)

    @mcp.tool()
    def sd_render_material(
        graph_id: str,
        mesh: Literal["plane", "sphere", "cylinder"] = "plane",
        size: Literal[256, 512, 1024] = 512,
        preset: Literal["front", "grazing", "closeup", "tiling"] = "front",
        camera_xy: Optional[tuple[float, float]] = None,
        distance: Optional[float] = None,
        fov: float = 30.0,
        sun_xy: Optional[tuple[float, float]] = None,
        sun_intensity: Optional[float] = None,
        sky_intensity: Optional[float] = None,
        environment_rotation: float = 0.0,
        exposure: float = 0.0,
        tiling: Optional[float] = None,
        displacement: float = _DEFAULT_DISPLACEMENT,
        lighting: Lighting = "auto",
        controls: Optional[dict[str, Any]] = None,
        render_pass: Literal[
            "output", "raw_irradiance", "raw_specular", "normalws", "normal", "uv"
        ] = "output",
        cache: bool = True,
        quality: Literal["preview", "final"] = "preview",
        diffuse_samples: Literal[16, 32, 64, 128] = 128,
        supersampling: Optional[Literal[1, 2, 4]] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Native PBR preview. Auto uses a graph environment if connected, otherwise neutral studio (physical sky for explicit sun/sky controls). Studio and physical_sky override graph lighting. XY/intensities 0..1, exposure -4..4 EV, rotation degrees, tiling 1..6, displacement 0..0.5. Bridge 0.5.3+. Beauty uses 4x4 SSAA in both preview and final unless explicitly overridden. Raw passes stay native."""
        if supersampling is None:
            supersampling = 4 if render_pass == "output" else 1
        if supersampling > 1 and render_pass != "output":
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "Raw passes require native resolution.",
                )
            )
        explicit_sky = any(
            v is not None for v in (sun_xy, sun_intensity, sky_intensity)
        )
        if explicit_sky and lighting in ("studio", "graph"):
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "Sun/sky controls require auto or physical_sky.",
                )
            )
        options = dict(_PRESETS[preset])
        if lighting != "physical_sky" and not explicit_sky:
            options.pop("sun_xy", None)
        for key, value in (
            ("camera_xy", camera_xy),
            ("distance", distance),
            ("sun_xy", sun_xy),
            ("sun_intensity", sun_intensity),
            ("sky_intensity", sky_intensity),
            ("tiling", tiling),
        ):
            if value is not None:
                options[key] = list(value) if isinstance(value, tuple) else value
        params = dict(
            graph_id=graph_id,
            mesh=mesh,
            size=size * supersampling,
            fov=fov,
            lighting=lighting,
            preset=preset,
            environment_rotation=environment_rotation,
            exposure=exposure,
            displacement=displacement,
            timeout_ms=90000,
            **options,
        )
        params.update(
            cache=cache,
            diffuse_samples=diffuse_samples,
            controls=controls or {},
            passes=[render_pass],
        )
        if params["size"] > 1024:
            params["timeout_ms"] = 300000
        try:
            import base64
            import io

            info = client.call(
                "preview.render_material",
                params,
                instance_id=instance_id,
                timeout_sec=params["timeout_ms"] / 1000 + 5,
            )
            images = lookdev.consume(
                info,
                config.state_dir,
                instance_id or info["instance_id"],
                [render_pass],
                params["size"],
            )
            lookdev.verify_samples(info, diffuse_samples)
            if (
                info.get("controls") != params["controls"]
                or info["graph_id"] != graph_id
            ):
                raise ValueError("Unconfirmed graph or controls")
            if not (explicit_sky and lighting == "auto"):
                _check_lighting(info, lighting)
            image = lookdev.resolve_samples(images, size, supersampling)[render_pass]
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            return image_and_text_result(
                base64.b64encode(buffer.getvalue()).decode(),
                dict(
                    ok=True,
                    render_pass=render_pass,
                    preset=preset,
                    quality=quality,
                    supersampling=supersampling,
                    returned_size=[size, size],
                    displacement=displacement,
                    **info,
                ),
            )
        except BridgeRPCError as err:
            return error_result(err)
        except (OSError, ValueError) as exc:
            return error_result(
                BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", str(exc)
                )
            )

    @mcp.tool()
    def sd_review_material(
        graph_id: str,
        views: Optional[list[ViewName]] = None,
        tile_size: Literal[256, 512] = 256,
        exposure: float = 0.0,
        environment_rotation: float = 0.0,
        displacement: float = _DEFAULT_DISPLACEMENT,
        lighting: Lighting = "auto",
        page: Optional[str] = None,
        controls: Optional[dict[str, Any]] = None,
        cache: bool = True,
        quality: Literal["preview", "final"] = "preview",
        diffuse_samples: Literal[16, 32, 64, 128] = 128,
        supersampling: Optional[Literal[1, 2, 4]] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """LookDev sheet. Choose explicit ordered views or one page from sd_plan_material_review. Scalar coat requires clearcoat_weight. Overrides are isolated. Cube is approximate. Bridge 0.5.3+. Beauty and Cube default to 4x4 SSAA, except quick preview (2x2). Data passes use nearest sampling."""
        if supersampling is None:
            supersampling = 2 if page == "quick" and quality == "preview" else 4
        timeout_ms = 300000 if tile_size * supersampling > 1024 else 90000
        if not graph_id.strip() or (
            views is not None
            and (
                page is not None
                or not 2 <= len(views) <= 9
                or len(set(views)) != len(views)
            )
        ):
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "Provide graph_id and one page or 2-9 distinct views.",
                )
            )
        if not (
            -4 <= exposure <= 4
            and -360 <= environment_rotation <= 360
            and 0 <= displacement <= 0.5
        ):
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "Invalid review settings.",
                )
            )
        report = {}
        records = {}
        names = list(_DEFAULT_VIEWS) if views is None else views
        try:
            if views is None or controls:
                snapshot = lookdev.snapshot_for(client, graph_id, instance_id)
                instance_id = snapshot["instance_id"]
                if page is not None or controls or "lookdev" in snapshot:
                    report = lookdev.describe(
                        snapshot, controls or {}, lighting, displacement
                    )
                    if views is None and page in (
                        None,
                        "overview",
                        "metallic",
                        "anisotropy",
                        "sss",
                    ):
                        keys = {
                            "metallic": "metallic",
                            "anisotropy": "anisotropylevel",
                            "sss": "translucency",
                        }
                        focus = [
                            r
                            for r in report["channels"]
                            if r["channel"]
                            in ([keys[page]] if page in keys else keys.values())
                            and r["pin"]
                        ]
                        collect(client, config.state_dir, snapshot, focus)
                    lookdev.pages_for(report)
                    hints.review(report, [page] if page else [])
                    if views is None:
                        page = page or "overview"
                        if page not in report["pages"]:
                            raise BridgeRPCError(
                                ErrorCode.INVALID_PARAMS, "INVALID_PARAMS",
                                report["skipped"].get(
                                    page,
                                    "Unavailable page. Check sd_plan_material_review.",
                                ),
                                data={"knowledge": report["knowledge"]} if "knowledge" in report else {},
                            )
                        names = report["pages"][page]["tiles"]
                        if page not in ("quick", "overview"):
                            base = dict(
                                graph_id=graph_id,
                                size=tile_size,
                                cache=cache,
                                controls=controls or {},
                                exposure=exposure,
                                displacement=displacement,
                                environment_rotation=environment_rotation,
                                timeout_ms=timeout_ms,
                                diffuse_samples=diffuse_samples,
                                lighting=lighting,
                            )
                            report.update(
                                quality=quality,
                                native_supersampling=supersampling,
                                diffuse_samples=diffuse_samples,
                            )
                            png, result = lookdev.special(
                                client,
                                config.state_dir,
                                snapshot,
                                report,
                                page,
                                base,
                                _PRESETS,
                                _check_lighting,
                                supersampling,
                            )
                            return image_and_text_result(png, hints.review(result, [page]))
        except BridgeRPCError as err:
            return error_result(err)
        except (ValueError, OSError) as exc:
            return error_result(
                BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", str(exc)
                )
            )
        tiles = []
        warnings = report.get("warnings", [])
        revision = report.get("revision")
        maps = None
        map_names = set(names) - _PRESETS.keys()
        requested_maps = map_names | (_CUBE_MAPS if "cube" in names else set())
        environments = {}
        checked_maps = []
        try:
            prepared = {}
            if page in ("quick", "overview") and report["capabilities"].get(
                "batch_render"
            ):
                prepared, maps = request_review_batch(
                    client,
                    config.state_dir,
                    report,
                    names,
                    _PRESETS,
                    requested_maps,
                    tile_size,
                    supersampling,
                    exposure,
                    environment_rotation,
                    diffuse_samples,
                    cache,
                    _check_lighting,
                )
                if prepared:
                    summary = snapshot
            maps_checked = False
            for name in names:
                uv = None
                if name == "cube" or name in map_names:
                    if maps is None:
                        summary, maps = load_material_maps(
                            client,
                            config.state_dir,
                            graph_id,
                            instance_id,
                            revision,
                            requested_maps,
                        )
                        instance_id = summary["instance_id"]
                        revision = summary["revision"]
                    if not maps_checked:
                        maps_checked = True
                        if "tiling" in names:
                            for channel, im in maps.items():
                                sample = np.asarray(im, dtype=np.float32) / 255.0
                                result = _check_tiling(sample)
                                del sample
                                if not result.get("skipped"):
                                    checked_maps.append(channel)
                                warnings.extend(
                                    f"{channel}: {w}"
                                    for w in result.get("warnings", [])
                                )
                    if name in map_names:
                        if name not in maps:
                            warnings.append(name + ": not connected")
                        tiles.append((name, _map_tile(maps, name, tile_size)))
                        environments[name] = "unlit"
                        continue
                    if not _CUBE_MAPS.intersection(maps):
                        warnings.append("cube: no supported display maps")
                        tiles.append((name, _map_tile({}, name, tile_size)))
                        environments[name] = "unavailable"
                        continue
                    info = summary
                    image = shade_cube(
                        maps, tile_size, exposure, environment_rotation, supersampling
                    )
                    environments[name] = "software_studio"
                else:
                    if name in prepared:
                        info, image, uv = prepared[name]
                    else:
                        options = view_options(name, _PRESETS, lighting)
                        params = dict(
                            graph_id=graph_id,
                            size=tile_size * supersampling,
                            exposure=exposure,
                            environment_rotation=environment_rotation,
                            displacement=displacement,
                            lighting=lighting,
                            timeout_ms=timeout_ms,
                            diffuse_samples=diffuse_samples,
                            **options,
                        )
                        params["cache"] = cache
                        params["passes"] = ["output", "uv"]
                        if controls:
                            params["controls"] = controls
                        info = client.call(
                            "preview.render_material",
                            params,
                            instance_id=instance_id,
                            timeout_sec=timeout_ms / 1000 + 5,
                        )
                        if "pass_paths" in info:
                            images = lookdev.consume(
                                info,
                                config.state_dir,
                                instance_id or info["instance_id"],
                                params["passes"],
                                params["size"],
                            )
                            lookdev.resolve_samples(images, tile_size, supersampling)
                            image, uv = images["output"], images["uv"]
                        else:
                            # Older bridges only return beauty.
                            image = load_preview_pil_and_cleanup(
                                state_dir=config.state_dir,
                                instance_id=instance_id or info["instance_id"],
                                relative_path=info["relative_path"],
                            )
                            image = lookdev.resolve_samples(
                                {"output": image}, tile_size, supersampling
                            )["output"]
                        if controls and info.get("controls") != controls:
                            raise ValueError("Unconfirmed material controls")
                        _check_lighting(info, lighting)
                        lookdev.verify_samples(info, diffuse_samples)
                    environments[name] = info["environment"]
                instance_id = instance_id or info["instance_id"]
                if instance_id != info["instance_id"]:
                    raise BridgeRPCError(
                        ErrorCode.STALE_TARGET,
                        "STALE_TARGET",
                        "Designer instance changed.",
                    )
                revision = revision or info["revision"]
                if (
                    not revision
                    or info["revision"] != revision
                    or info["graph_id"] != graph_id
                ):
                    raise BridgeRPCError(
                        ErrorCode.STALE_TARGET,
                        "STALE_TARGET",
                        "Graph changed during review. Retry.",
                    )
                if image.size != (tile_size, tile_size):
                    raise BridgeRPCError(
                        ErrorCode.PREVIEW_UNAVAILABLE,
                        "PREVIEW_UNAVAILABLE",
                        "Unexpected render size.",
                    )
                mask, mask_source = lookdev.coverage(image, uv)
                stats = lookdev.metrics(image, mask)
                records[name] = dict(
                    metrics=stats,
                    mask_source=mask_source,
                    native_size=info.get("original_size") if name != "cube" else None,
                    supersampling=supersampling,
                    render_size=[tile_size * supersampling] * 2,
                    cache_validation=info.get("cache_validation"),
                    settings=info.get("settings"),
                    channels=info.get("channels"),
                    cache=info.get("cache"),
                    light_settings=info.get("light_settings"),
                    backend="approximate" if name == "cube" else "native",
                )
                if stats.get("warning"):
                    warnings.append(f"{name}: {stats['warning']}")
                tiles.append((name, image))
            lookdev.bindings(report, records.values())
            captions = {
                name: "cube  /  approximate"
                if name == "cube" and env == "software_studio"
                else f"{name}  /  {env.replace('_', ' ')}"
                for name, env in environments.items()
            }
            png, meta = build_contact_sheet_png(
                tiles, tile_size=tile_size, captions=captions
            )
            return image_and_text_result(
                png,
                {
                    "ok": True,
                    "instance_id": instance_id,
                    "graph_id": graph_id,
                    **report,
                    "page": page,
                    "renders": records,
                    "batched_views": list(prepared),
                    "native_supersampling": supersampling,
                    "quality": quality,
                    "diffuse_samples": diffuse_samples,
                    "exposure": exposure,
                    "environment_rotation": environment_rotation,
                    "revision": revision,
                    "warnings": warnings,
                    "displacement": displacement,
                    "environments": environments,
                    "display_seam_checks": checked_maps,
                    **(
                        {"cube_source": "software_display_maps"}
                        if "cube" in names
                        else {}
                    ),
                    **meta,
                },
            )
        except BridgeRPCError as err:
            return error_result(err)
        except (OSError, ValueError) as exc:
            return error_result(
                BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE, "PREVIEW_UNAVAILABLE", str(exc)
                )
            )

    @mcp.tool()
    def sd_get_3d_view_state(
        diagnostics: bool = False, instance_id: Optional[str] = None
    ) -> CallToolResult:
        """Read 3D panel availability and title hints. Diagnostics lists Qt metadata and resource primitives, not verified controls."""
        return run_bridge_tool(
            lambda: client.call(
                "preview.view_state",
                {"diagnostics": diagnostics},
                instance_id=instance_id,
            )
        )

    @mcp.tool()
    def sd_render_viewport(
        max_width: int = 1024, instance_id: Optional[str] = None
    ) -> CallToolResult:
        """Read the current visible 3D framebuffer only. Downscale without changing the renderer. No widget, desktop or graph fallback."""
        if not 128 <= max_width <= 2048:
            return error_result(
                BridgeRPCError(
                    ErrorCode.INVALID_PARAMS,
                    "INVALID_PARAMS",
                    "Use max_width 128..2048.",
                )
            )
        return _capture("3d_view", max_width, False, None, instance_id, True)

    @mcp.tool()
    def sd_capture_viewport(
        target: Literal["3d_view", "2d_view", "graph_view", "main_window"] = "3d_view",
        max_width: int = 1024,
        fallback_contact_sheet: bool = True,
        graph_id: Optional[str] = None,
        instance_id: Optional[str] = None,
    ) -> CallToolResult:
        """Capture Designer's 3D View, 2D View, Graph View, or Main Window as PNG ImageContent.

        Desktop capture is disabled. When the
        target widget is unavailable, minimized or returns a blank 3D frame and fallback_contact_sheet=True, automatically
        returns a labeled PBR contact sheet with capture_fallback_reason noted.
        """
        return _capture(
            target, max_width, fallback_contact_sheet, graph_id, instance_id, False
        )

    def _capture(
        target,
        max_width,
        fallback_contact_sheet,
        graph_id,
        instance_id,
        framebuffer_only,
    ):
        try:
            cap_info = client.call(
                "preview.read_framebuffer"
                if framebuffer_only
                else "preview.capture_viewport",
                {"target": target},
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
