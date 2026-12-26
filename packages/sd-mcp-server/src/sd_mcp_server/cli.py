from __future__ import annotations

import argparse
import os
import sys
from typing import Optional

from .config import ServerConfig
from .http_transport import build_streamable_http_app
from .server import configure_stderr_logging, create_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sd-mcp-server",
        description="Model Context Protocol (MCP) server for Adobe Substance 3D Designer",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=None,
        help="MCP transport mode: stdio (default) or authenticated loopback streamable-http.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Loopback host for Substance Designer plugin IPC (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Default TCP port for Substance Designer plugin IPC (default: 9877).",
    )
    parser.add_argument(
        "--http-host",
        default=None,
        help="Loopback bind host for Streamable HTTP mode (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=None,
        help="Bind port for Streamable HTTP mode (default: 8765).",
    )
    parser.add_argument(
        "--http-path",
        default=None,
        help="MCP endpoint path for Streamable HTTP mode (default: /mcp).",
    )
    parser.add_argument(
        "--http-token-env",
        default=None,
        help="Environment variable holding the independent Bearer token for Streamable HTTP (default: SD_MCP_HTTP_TOKEN).",
    )
    parser.add_argument(
        "--allowed-origins",
        default=None,
        help="Comma-separated exclusive allowlist of Origin headers for Streamable HTTP.",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override state directory containing instances.json, tokens/, and tmp/ (default: ~/.sd_mcp).",
    )
    parser.add_argument(
        "--preview-size",
        type=int,
        default=None,
        help="Default max pixel dimension for sd_preview_node PNG images (default: 512).",
    )
    parser.add_argument(
        "--toolsets",
        default=None,
        help="Comma-separated toolsets to register (inspect,authoring,vision,publishing,advanced).",
    )
    parser.add_argument(
        "--tool-profile",
        choices=["full", "material"],
        default=None,
        help="Limit enabled toolsets to the material preset workflow. Default: full.",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="Logging level written strictly to stderr (DEBUG, INFO, WARNING, ERROR).",
    )
    parser.add_argument(
        "--enable-developer-tools",
        action="store_true",
        default=None,
        help="Register optional sd_execute_python tool (stdio only; still requires Designer UI toggle + per-call approval).",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    # Configure stderr logging immediately before any other initialization.
    configure_stderr_logging("INFO")
    args = build_parser().parse_args(argv)
    try:
        config = ServerConfig.from_env(**vars(args))
    except ValueError as exc:
        print(f"Invalid server configuration: {exc}", file=sys.stderr)
        return 2
    mcp, client = create_server(config)
    try:
        if config.transport == "streamable-http":
            token = os.environ.get(config.http_token_env, "").strip()
            if not token:
                print(
                    f"Error: Streamable HTTP requires bearer token in env var '{config.http_token_env}'.",
                    file=sys.stderr,
                )
                return 2
            import uvicorn

            app = build_streamable_http_app(
                mcp,
                bearer_token=token,
                http_host=config.http_host,
                streamable_http_path=config.http_path,
                allowed_origins=config.allowed_origins,
            )
            uvicorn.run(
                app,
                host=config.http_host,
                port=config.http_port,
                log_level=config.log_level.lower(),
                ws="none",
            )
        else:
            mcp.run(transport="stdio")
    except ValueError as exc:
        print(f"Server startup failed: {exc}", file=sys.stderr)
        return 2
    finally:
        client.close_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
