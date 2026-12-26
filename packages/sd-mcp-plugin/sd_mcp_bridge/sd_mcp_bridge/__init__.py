from __future__ import annotations

import errno
import logging
import os
from typing import Any, Optional

from .handlers import build_handler_registry
from .handlers.python_exec import PermissionController
from .instances import InstanceRegistry
from .main_dispatcher import MainThreadDispatcher
from .operations import OperationStore
from .protocol import DEFAULT_HOST, DEFAULT_PORT
from .qt_compat import QT_BINDING_NAME, has_qt_app
from .revisions import HandleRegistry
from .rpc_server import PluginRPCServer
from .sd_env import SDEnv
from .sdk_errors import SDK_ERRORS
from .ui_panel import create_bridge_dock_panel

logger = logging.getLogger("sd_mcp_bridge")

_bridge_state: Optional[dict[str, Any]] = None


def _get_configured_port() -> int:
    raw = os.environ.get("SD_MCP_PORT", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_PORT


def start_bridge(
    *,
    env: Optional[SDEnv] = None,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    use_qt: Optional[bool] = None,
    registry: Optional[InstanceRegistry] = None,
) -> dict[str, Any]:
    global _bridge_state
    if _bridge_state is not None:
        return _bridge_state

    sd_env = env or SDEnv()
    inst_registry = registry or InstanceRegistry()
    instance_id = InstanceRegistry.generate_instance_id()
    auth_token = InstanceRegistry.generate_auth_token()

    handles = HandleRegistry(sd_env)
    # The dock restores its local preference only after it can ask for approval.
    permissions = PermissionController()
    handlers = build_handler_registry(
        handles=handles,
        instance_id=instance_id,
        env=sd_env,
        state_dir=inst_registry.state_dir,
        permissions=permissions,
    )
    dispatcher = MainThreadDispatcher(handlers, use_qt=use_qt)
    op_store = OperationStore(instance_id=instance_id)

    dock_ref: dict[str, Any] = {"append_log": None}

    def _on_rpc_log(msg: str) -> None:
        logger.info("[sd_mcp_bridge] %s", msg)
        fn = dock_ref.get("append_log")
        if fn is not None:
            fn(msg)

    listen_port = _get_configured_port() if port is None else port
    rpc_server = PluginRPCServer(
        dispatcher=dispatcher,
        instance_id=instance_id,
        auth_token=auth_token,
        operation_store=op_store,
        registry=inst_registry,
        host=host,
        port=listen_port,
        designer_version=sd_env.get_designer_version(),
        qt_binding=sd_env.get_qt_binding(),
        on_log=_on_rpc_log,
    )

    try:
        try:
            bound_port = rpc_server.start()
        except OSError as exc:
            if (
                port is not None
                or os.environ.get("SD_MCP_PORT")
                or exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013)
            ):
                raise
            rpc_server.port = 0
            bound_port = rpc_server.start()
    except SDK_ERRORS:
        dispatcher.shutdown()
        rpc_server.stop()
        raise

    _bridge_state = {
        "instance_id": instance_id,
        "auth_token": auth_token,
        "host": host,
        "port": bound_port,
        "env": sd_env,
        "registry": inst_registry,
        "dispatcher": dispatcher,
        "handles": handles,
        "permissions": permissions,
        "dock_ref": dock_ref,
        "dock_panel": None,
        "operation_store": op_store,
        "server": rpc_server,
        "menu_object_name": None,
    }
    return _bridge_state


def stop_bridge() -> None:
    global _bridge_state
    state = _bridge_state
    _bridge_state = None
    if state is None:
        return

    state["permissions"].set_allow_execute_python(False)
    state["permissions"].set_approval_callback(None)
    state["dock_ref"]["append_log"] = None
    if state.get("dock_panel"):
        try:
            state["dock_panel"]["widget"].deleteLater()
        except SDK_ERRORS:
            logger.warning("Could not dispose the bridge dock widget.")
    menu_name = state.get("menu_object_name")
    if menu_name:
        try:
            ui_mgr = state["env"].get_ui_mgr()
            if ui_mgr is not None and hasattr(ui_mgr, "deleteMenu"):
                ui_mgr.deleteMenu(menu_name)
        except SDK_ERRORS:
            pass

    try:
        state["dispatcher"].shutdown()
        if "close_callback" in state:
            state["env"].get_app().unregisterCallback(state["close_callback"])
    finally:
        state["server"].stop()


def initializeSDPlugin() -> None:
    """Adobe Substance 3D Designer plugin entry point."""
    if not has_qt_app():
        raise RuntimeError("Designer requires a Qt event loop for main-thread dispatch")
    state = start_bridge(use_qt=True)
    app = state["env"].get_app()
    if hasattr(app, "registerAfterFileClosedCallback") and "close_callback" not in state:
        state["close_callback"] = app.registerAfterFileClosedCallback(state["handles"].invalidate_closed)
    try:
        ui_mgr = state["env"].get_ui_mgr()
        if ui_mgr is not None and hasattr(ui_mgr, "newMenu"):
            menu_obj_name = "sd_mcp_bridge_menu"
            menu = ui_mgr.newMenu("MCP Bridge", menu_obj_name)
            action = menu.addAction(
                f"Status: Listening on {state['host']}:{state['port']} ({state['instance_id']})"
            )
            action.setEnabled(False)
            state["menu_object_name"] = menu_obj_name
        if ui_mgr is not None:
            dock = create_bridge_dock_panel(
                ui_mgr=ui_mgr,
                instance_id=state["instance_id"],
                host=state["host"],
                port=state["port"],
                permissions=state["permissions"],
            )
            if dock is not None:
                state["dock_panel"] = dock
                state["dock_ref"]["append_log"] = dock["append_log"]
    except SDK_ERRORS:
        pass
    logger.info(
        "[sd_mcp_bridge] Initialized on %s:%s (instance=%s, qt=%s)",
        state["host"],
        state["port"],
        state["instance_id"],
        QT_BINDING_NAME,
    )


def uninitializeSDPlugin() -> None:
    """Adobe Substance 3D Designer plugin unload entry point."""
    stop_bridge()
    logger.info("[sd_mcp_bridge] Uninitialized.")
