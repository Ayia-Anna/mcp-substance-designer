from __future__ import annotations

from typing import Any, Optional

from mcp.types import CallToolResult

from ..config import ServerConfig
from ..protocol import BridgeRPCError, ErrorCode
from ..rpc_client import BridgeClientManager
from .common import ensure_operation_id, error_result, run_bridge_tool


def register_developer_tools(
    mcp: Any,
    client: BridgeClientManager,
    config: ServerConfig,
) -> None:
    """Register optional high-privilege developer tools (stdio only; NEVER registered by default)."""
    if config.transport != "stdio" or not config.enable_developer_tools:
        return

    @mcp.tool()
    def sd_execute_python(
        code: str,
        wrap_undo: bool = True,
        undo_label: str = "MCP: Execute Python",
        instance_id: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> CallToolResult:
        """Execute custom Python inside Designer's main thread (high-privilege escape hatch).

        Disabled by default. Requires BOTH server startup flag (--enable-developer-tools over stdio)
        AND live user authorization + per-call approval inside Designer's MCP Bridge Dock panel.
        Revoking permission in Designer takes effect immediately even if cached by the client.
        """
        if config.transport != "stdio":
            return error_result(
                BridgeRPCError(
                    ErrorCode.PERMISSION_DENIED,
                    "PERMISSION_DENIED",
                    "sd_execute_python is strictly disabled over non-stdio transports.",
                )
            )
        op_id = ensure_operation_id(operation_id, "exec_py")
        return run_bridge_tool(
            lambda: client.call(
                "developer.execute_python",
                {
                    "code": code,
                    "wrap_undo": wrap_undo,
                    "undo_label": undo_label,
                    "transport": config.transport,
                    "operation_id": op_id,
                },
                instance_id=instance_id,
            )
        )
