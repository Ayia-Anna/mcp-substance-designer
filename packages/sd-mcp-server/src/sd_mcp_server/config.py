from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .protocol import DEFAULT_HOST, DEFAULT_PORT

ALL_PHASE1_TOOLSETS = frozenset({"inspect", "authoring", "vision", "publishing"})
ALL_SUPPORTED_TOOLSETS = frozenset({"inspect", "authoring", "vision", "publishing", "advanced"})


def default_state_dir() -> Path:
    env_dir = os.environ.get("SD_MCP_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".sd_mcp").resolve()


@dataclass
class ServerConfig:
    transport: str = "stdio"
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    state_dir: Path = field(default_factory=default_state_dir)
    preview_size: int = 512
    log_level: str = "INFO"
    toolsets: set[str] = field(default_factory=lambda: set(ALL_SUPPORTED_TOOLSETS))
    caller_id: str = field(default_factory=lambda: f"mcp_caller_{os.getpid()}_{secrets.token_hex(4)}")
    rpc_timeout_sec: float = 30.0
    enable_developer_tools: bool = False
    http_host: str = DEFAULT_HOST
    http_port: int = 8765
    http_path: str = "/mcp"
    http_token_env: str = "SD_MCP_HTTP_TOKEN"
    allowed_origins: list[str] = field(default_factory=list)
    allowed_roots: list[Path] = field(default_factory=list)

    tool_profile: str = "full"

    @classmethod
    def from_env(
        cls,
        *,
        transport: Optional[str] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        state_dir: Optional[str] = None,
        preview_size: Optional[int] = None,
        log_level: Optional[str] = None,
        toolsets: Optional[str] = None,
        tool_profile: Optional[str] = None,
        caller_id: Optional[str] = None,
        enable_developer_tools: Optional[bool] = None,
        http_host: Optional[str] = None,
        http_port: Optional[int] = None,
        http_path: Optional[str] = None,
        http_token_env: Optional[str] = None,
        allowed_origins: Optional[str] = None,
    ) -> "ServerConfig":
        eff_transport = (transport or os.environ.get("SD_MCP_TRANSPORT") or "stdio").strip().lower()
        if eff_transport not in ("stdio", "streamable-http"):
            raise ValueError("Unknown SD_MCP_TRANSPORT.")
        eff_host = (host or os.environ.get("SD_MCP_HOST") or DEFAULT_HOST).strip()
        eff_port = int(port if port is not None else (os.environ.get("SD_MCP_PORT") or DEFAULT_PORT))
        eff_state_dir = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
        eff_preview_size = int(
            preview_size if preview_size is not None else (os.environ.get("SD_MCP_PREVIEW_SIZE") or 512)
        )
        eff_log_level = (log_level or os.environ.get("SD_MCP_LOG_LEVEL") or "INFO").strip().upper()
        raw_toolsets = toolsets or os.environ.get("SD_MCP_TOOLSETS")
        if raw_toolsets:
            parsed = {t.strip().lower() for t in raw_toolsets.split(",") if t.strip()}
            # Always keep inspect so status/revision/operation recovery remain available.
            parsed.add("inspect")
            eff_toolsets = parsed & ALL_SUPPORTED_TOOLSETS
        else:
            eff_toolsets = set(ALL_SUPPORTED_TOOLSETS)

        profile = (tool_profile or os.environ.get("SD_MCP_TOOL_PROFILE") or "full").strip().lower()
        if profile not in {"full", "material"}:
            raise ValueError("Unknown SD_MCP_TOOL_PROFILE.")

        eff_caller_id = caller_id or os.environ.get("SD_MCP_CALLER_ID") or f"mcp_caller_{os.getpid()}_{secrets.token_hex(4)}"
        eff_dev = (
            bool(enable_developer_tools)
            if enable_developer_tools is not None
            else os.environ.get("SD_MCP_ENABLE_DEVELOPER", "").strip().lower() in ("1", "true", "yes")
        )
        # Hard guard: developer tools are strictly forbidden outside local stdio.
        if eff_transport != "stdio":
            eff_dev = False

        eff_http_host = (http_host or os.environ.get("SD_MCP_HTTP_HOST") or DEFAULT_HOST).strip()
        eff_http_port = int(
            http_port if http_port is not None else (os.environ.get("SD_MCP_HTTP_PORT") or 8765)
        )
        if eff_transport == "streamable-http" and not 1 <= eff_http_port <= 65535:
            raise ValueError("HTTP port must be between 1 and 65535.")
        eff_http_path = (http_path or os.environ.get("SD_MCP_HTTP_PATH") or "/mcp").strip()
        eff_http_token_env = (http_token_env or os.environ.get("SD_MCP_HTTP_TOKEN_ENV") or "SD_MCP_HTTP_TOKEN").strip()
        raw_origins = allowed_origins or os.environ.get("SD_MCP_ALLOWED_ORIGINS") or ""
        eff_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]

        raw_roots = os.environ.get("SD_MCP_ALLOWED_ROOTS", "").strip()
        if raw_roots:
            eff_roots = [Path(p.strip()).expanduser().resolve() for p in raw_roots.split(os.pathsep) if p.strip()]
        else:
            eff_roots = [(Path.home() / "Documents" / "SubstanceDesignerMCP").resolve()]

        return cls(
            transport=eff_transport,
            host=eff_host,
            port=eff_port,
            state_dir=eff_state_dir,
            preview_size=max(64, min(2048, eff_preview_size)),
            log_level=eff_log_level,
            toolsets=eff_toolsets,
            tool_profile=profile,
            caller_id=eff_caller_id,
            enable_developer_tools=eff_dev,
            http_host=eff_http_host,
            http_port=eff_http_port,
            http_path=eff_http_path,
            http_token_env=eff_http_token_env,
            allowed_origins=eff_origins,
            allowed_roots=eff_roots,
        )
