from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from ..revisions import HandleRegistry
from ..sd_env import SDEnv
from ..sd_value_codec import SDValueCodec
from .nodes import NodeHandlers
from .phase2 import Phase2Handlers
from .phase3 import Phase3Handlers
from .preview import PreviewHandlers
from .python_exec import PermissionController, PythonExecHandler
from .workspace import WorkspaceHandlers


def build_handler_registry(
    *,
    instance_id: str,
    env: SDEnv,
    state_dir: Optional[Path] = None,
    handles: Optional[HandleRegistry] = None,
    permissions: Optional[PermissionController] = None,
) -> dict[str, Callable[[dict], dict]]:
    handles = handles or HandleRegistry(env)
    permissions = permissions or PermissionController()
    codec = SDValueCodec(env)

    workspace = WorkspaceHandlers(
        instance_id=instance_id,
        env=env,
        handles=handles,
        codec=codec,
        permissions=permissions,
    )
    nodes = NodeHandlers(
        instance_id=instance_id,
        env=env,
        handles=handles,
        codec=codec,
    )
    preview = PreviewHandlers(
        instance_id=instance_id,
        env=env,
        handles=handles,
        codec=codec,
        state_dir=state_dir,
    )
    phase2 = Phase2Handlers(
        instance_id=instance_id,
        env=env,
        handles=handles,
        codec=codec,
        node_handlers=nodes,
    )
    phase3 = Phase3Handlers(
        instance_id=instance_id,
        env=env,
        handles=handles,
        codec=codec,
        node_handlers=nodes,
        state_dir=state_dir,
    )
    py_exec = PythonExecHandler(
        instance_id=instance_id,
        env=env,
        permissions=permissions,
    )

    return {
        "workspace.get_status": workspace.get_status,
        "workspace.list_packages": workspace.list_packages,
        "workspace.create_package": workspace.create_package,
        "workspace.open_package": phase2.open_package,
        "workspace.save_package": workspace.save_package,
        "workspace.import_resource": phase3.import_resource,
        "workspace.create_graph": phase2.create_graph,
        "workspace.close_home_screen": phase3.close_home_screen,
        "workspace.open_graph": phase2.open_graph,
        "workspace.set_graph_properties": phase2.set_graph_properties,
        "workspace.get_selection": workspace.get_selection,
        "workspace.get_graph_summary": workspace.get_graph_summary,
        "graph.get_node_detail": phase2.get_node_detail,
        "graph.create_node": nodes.create_node,
        "graph.delete_nodes": phase2.delete_nodes,
        "graph.connect_nodes": nodes.connect_nodes,
        "graph.disconnect_nodes": nodes.disconnect_nodes,
        "graph.set_node_parameters": nodes.set_node_parameters,
        "graph.compute": nodes.compute_graph,
        "graph.get_node_bboxes": phase2.get_node_bboxes,
        "graph.apply_layout": phase2.apply_layout,
        "graph.manage_annotations": phase2.manage_annotations,
        "graph.setup_pbr_outputs": phase2.setup_pbr_outputs,
        "graph.build_batch": phase2.build_batch,
        "graph.expose_parameter": phase3.expose_parameter,
        "graph.edit_function_graph": phase3.edit_function_graph,
        "graph.manage_presets": phase3.manage_presets,
        "graph.generate_thumbnail": phase3.generate_thumbnail,
        "graph.undo_redo": phase3.undo_redo,
        "catalog.get_roots": phase2.catalog_get_roots,
        "catalog.inspect_node_schema": phase2.catalog_inspect_node_schema,
        "preview.export_node_texture": preview.export_node_texture,
        "preview.export_node_npy": preview.export_node_npy,
        "preview.render_material": preview.render_material,
        "preview.render_material_batch": preview.render_material_batch,
        "preview.view_state": phase3.view_state,
        "preview.read_framebuffer": phase3.read_framebuffer,
        "preview.capture_viewport": phase3.capture_viewport,
        "export.bitmaps": phase3.export_bitmaps,
        "export.publish_sbsar": phase3.publish_sbsar,
        "developer.execute_python": py_exec.execute_python,
    }
