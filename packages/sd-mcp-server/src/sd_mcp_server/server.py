from __future__ import annotations

import logging
import sys
from typing import Optional

from mcp.server.mcpserver import MCPServer

from .catalog import NodeCatalog
from .config import ServerConfig
from .resources_prompts import register_resources_and_prompts
from .rpc_client import BridgeClientManager
from .tools import (
    register_advanced_tools,
    register_authoring_tools,
    register_developer_tools,
    register_inspect_tools,
    register_publishing_tools,
    register_vision_tools,
)


def configure_stderr_logging(level: str = "INFO") -> None:
    """Strictly route all logs to stderr so stdout stays 100% clean for MCP stdio JSON-RPC."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


def create_server(
    config: Optional[ServerConfig] = None,
) -> tuple[MCPServer, BridgeClientManager]:
    cfg = config or ServerConfig.from_env()
    configure_stderr_logging(cfg.log_level)

    mcp = MCPServer(
        name="substance_designer",
        instructions=(
            "Substance 3D Designer MCP Server (Phase 4). "
            "Discover instances with sd_list_instances when multiple Designer windows are open, "
            "verify library node URIs and pins via sd_search_nodes and sd_inspect_node_schema, "
            "search with sd_list_recipes, use sd_get_recipe(detail='summary') for controls, "
            "preflight sd_apply_recipe or sd_build_graph_batch with dry_run=true, always pass expected_revision "
            "from sd_get_graph_summary on writes, and query sd_get_operation_status after any timeout or disconnect."
        ),
    )

    client = BridgeClientManager(cfg)
    catalog = NodeCatalog(cfg.state_dir)

    if "inspect" in cfg.toolsets:
        register_inspect_tools(mcp, client, catalog)
    if "authoring" in cfg.toolsets:
        register_authoring_tools(mcp, client, catalog)
    if "vision" in cfg.toolsets:
        register_vision_tools(mcp, client, cfg)
    if "publishing" in cfg.toolsets:
        register_publishing_tools(mcp, client, cfg)
    if "advanced" in cfg.toolsets:
        register_advanced_tools(mcp, client)
    if cfg.enable_developer_tools and cfg.transport == "stdio":
        register_developer_tools(mcp, client, cfg)

    register_resources_and_prompts(mcp, client, catalog)

    return mcp, client
