from __future__ import annotations

import logging
import sys

from mcp.server.mcpserver import MCPServer

from .catalog import NodeCatalog
from .config import ServerConfig
from .knowledge.semantic import SemanticSearch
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
from .tools.knowledge import register_knowledge_tools

MATERIAL_TOOLS = frozenset(
    {
        "sd_list_instances",
        "sd_get_status",
        "sd_get_operation_status",
        "sd_list_packages",
        "sd_get_graph_summary",
        "sd_get_recipe",
        "sd_search_knowledge",
        "sd_get_material_guide",
        "sd_plan_material",
        "sd_create_package",
        "sd_open_package",
        "sd_open_graph",
        "sd_refresh_node_catalog",
        "sd_apply_recipe",
        "sd_save_package",
        "sd_analyze_texture",
        "sd_plan_material_review",
        "sd_review_material",
    }
)


class _MaterialTools:
    """Filter registration before generating schemas, without granting any toolset."""

    def __init__(self, server: MCPServer):
        self.server = server

    def tool(self, **options):
        def register(fn):
            if (options.get("name") or fn.__name__) in MATERIAL_TOOLS:
                return self.server.tool(**options)(fn)
            return fn

        return register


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
    config: ServerConfig | None = None,
) -> tuple[MCPServer, BridgeClientManager]:
    cfg = config or ServerConfig.from_env()
    configure_stderr_logging(cfg.log_level)

    compact = cfg.tool_profile == "material"
    mcp = MCPServer(
        name="substance_designer",
        instructions=(
            "Use only the tools available in this session. "
            "For material design or symptoms use sd_search_knowledge then sd_get_material_guide. "
            "Use sd_plan_material offline, check unbound and unsupported channels, preflight its apply_args "
            "with sd_apply_recipe plus graph_id and expected_revision, follow knowledge hints "
            "and use sd_plan_material_review on the live graph. "
            "Discover instances with sd_list_instances when multiple Designer windows are open. "
            "Preflight with dry_run=true, always pass expected_revision "
            "from sd_get_graph_summary on writes, and query sd_get_operation_status after any timeout or disconnect."
            + (
                ""
                if compact
                else " For custom graphs verify URIs and pins via sd_search_nodes and "
                "sd_inspect_node_schema, then preflight sd_build_graph_batch."
            )
        ),
    )

    client = BridgeClientManager(cfg)
    catalog = NodeCatalog(cfg.state_dir)
    tools = _MaterialTools(mcp) if compact else mcp

    if "inspect" in cfg.toolsets:
        search = SemanticSearch()
        client.resources.callback(search.close)
        register_knowledge_tools(tools, search)
        register_inspect_tools(tools, client, catalog)
    if "authoring" in cfg.toolsets:
        register_authoring_tools(tools, client, catalog)
    if "vision" in cfg.toolsets:
        register_vision_tools(tools, client, cfg)
    if "publishing" in cfg.toolsets:
        register_publishing_tools(tools, client, cfg)
    if "advanced" in cfg.toolsets and not compact:
        register_advanced_tools(mcp, client)
    if cfg.enable_developer_tools and cfg.transport == "stdio" and not compact:
        register_developer_tools(mcp, client, cfg)

    register_resources_and_prompts(mcp, client, catalog, compact=compact)

    return mcp, client
