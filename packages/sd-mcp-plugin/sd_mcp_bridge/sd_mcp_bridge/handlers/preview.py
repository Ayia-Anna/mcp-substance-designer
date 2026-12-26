from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ..protocol import BridgeRPCError, ErrorCode
from ..revisions import HandleRegistry, compute_graph_revision
from ..sd_env import SDEnv
from ..sd_value_codec import SDValueCodec
from ..texture_io import (
    DEFAULT_MAX_COMPUTE_RESOLUTION,
    export_node_preview_png,
    export_node_texture_npy,
)


class PreviewHandlers:
    def __init__(
        self,
        *,
        instance_id: str,
        env: SDEnv,
        handles: HandleRegistry,
        codec: SDValueCodec,
        state_dir: Optional[Path] = None,
    ) -> None:
        self.instance_id = instance_id
        self.env = env
        self.handles = handles
        self.codec = codec
        self.state_dir = state_dir

    def render_material(self, params: dict[str, Any]) -> dict[str, Any]:
        from .material import render

        return render(self, params)

    def render_material_batch(self, params: dict[str, Any]) -> dict[str, Any]:
        from .material_batch import render_batch

        return render_batch(self, params)

    def export_node_texture(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        node_id = params.get("node_id")
        output_pin = params.get("output_pin")
        max_compute_size = int(params.get("max_compute_size") or DEFAULT_MAX_COMPUTE_RESOLUTION)

        if not node_id or not isinstance(node_id, str):
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "preview.export_node_texture requires a non-empty 'node_id'.",
            )

        gid, graph = self.handles.resolve_graph(graph_id)
        node = graph.getNodeFromId(node_id)
        if node is None:
            raise BridgeRPCError(
                ErrorCode.STALE_TARGET,
                "STALE_TARGET",
                f"Node '{node_id}' does not exist in graph '{gid}'.",
            )

        rev = compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec)
        info = export_node_preview_png(
            env=self.env,
            graph=graph,
            node=node,
            output_pin=output_pin,
            instance_id=self.instance_id,
            graph_revision=rev,
            max_compute_size=max_compute_size,
            state_dir=self.state_dir,
        )
        info["instance_id"] = self.instance_id
        info["graph_id"] = gid
        return info

    def export_node_npy(self, params: dict[str, Any]) -> dict[str, Any]:
        graph_id = params.get("graph_id")
        node_id = params.get("node_id")
        output_pin = params.get("output_pin")
        max_compute_size = int(params.get("max_compute_size") or DEFAULT_MAX_COMPUTE_RESOLUTION)

        if not node_id or not isinstance(node_id, str):
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                "preview.export_node_npy requires a non-empty 'node_id'.",
            )

        gid, graph = self.handles.resolve_graph(graph_id)
        node = graph.getNodeFromId(node_id)
        if node is None:
            raise BridgeRPCError(
                ErrorCode.STALE_TARGET,
                "STALE_TARGET",
                f"Node '{node_id}' does not exist in graph '{gid}'.",
            )

        rev = compute_graph_revision(self.instance_id, gid, graph, self.env, self.codec)
        info = export_node_texture_npy(
            env=self.env,
            graph=graph,
            node=node,
            output_pin=output_pin,
            instance_id=self.instance_id,
            graph_revision=rev,
            max_compute_size=max_compute_size,
            state_dir=self.state_dir,
        )
        info["instance_id"] = self.instance_id
        info["graph_id"] = gid
        return info
