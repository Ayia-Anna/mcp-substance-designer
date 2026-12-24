from __future__ import annotations

import hmac
import re
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .protocol import is_loopback_host

MIN_BEARER_TOKEN_LEN = 16
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_HTTP_PATH = "/mcp"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _origin(value: str) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"https?://(?:[a-z0-9._-]+|\[[a-f0-9:]+\])(?::[0-9]{1,5})?", value, re.ASCII | re.I
    ):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.port == 0:
            return None
    except ValueError:
        return None
    return value.lower()


def is_origin_allowed(origin: str, allowed_origins: Optional[set[str]] = None) -> bool:
    clean = _origin(origin)
    if clean is None:
        return False
    if allowed_origins:
        return clean in allowed_origins
    return urlsplit(clean).hostname in _LOOPBACK_HOSTS


def _normalize_origins(origins):
    result = set()
    for value in origins or ():
        clean = _origin(value.strip().removesuffix("/"))
        if clean is None:
            raise ValueError(f"Invalid allowed origin: {value!r}")
        result.add(clean)
    return result


class MCPHttpSecurityMiddleware:
    """ASGI middleware enforcing Origin allowlisting and constant-time Bearer token auth.

    - Strictly checks Origin when present (disallowed Origin -> 403 Forbidden).
    - Strictly checks Authorization: Bearer <token> (missing/invalid -> 401 Unauthorized).
    - Session IDs are never accepted as authentication credentials.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        bearer_token: str,
        allowed_origins: Optional[Iterable[str]] = None,
    ) -> None:
        if not isinstance(bearer_token, str) or len(bearer_token.strip()) < MIN_BEARER_TOKEN_LEN:
            raise ValueError(
                f"Streamable HTTP requires an independent bearer token of at least {MIN_BEARER_TOKEN_LEN} characters."
            )
        self.app = app
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", bearer_token.strip()):
            raise ValueError("Invalid Bearer token syntax.")
        self._token = bearer_token.strip().encode("ascii")
        self._allowed_origins = _normalize_origins(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", [])
        origins = [v.decode("latin1") for k, v in headers if k.lower() == b"origin"]
        if len(origins) > 1 or (origins and not is_origin_allowed(origins[0], self._allowed_origins)):
            resp = JSONResponse(
                {"error": "forbidden_origin", "message": "Origin header is not permitted."},
                status_code=403,
            )
            await resp(scope, receive, send)
            return

        auth = [v for k, v in headers if k.lower() == b"authorization"]
        match = re.fullmatch(rb"Bearer +([^ ]+)", auth[0].strip(), re.I) if len(auth) == 1 else None
        if match is None or not hmac.compare_digest(match.group(1), self._token):
            resp = JSONResponse(
                {"error": "unauthorized", "message": "Valid Bearer token required."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def build_streamable_http_app(
    mcp: Any,
    *,
    bearer_token: str,
    http_host: str = DEFAULT_HTTP_HOST,
    streamable_http_path: str = DEFAULT_HTTP_PATH,
    allowed_origins: Optional[Iterable[str]] = None,
    stateless_http: bool = False,
) -> ASGIApp:
    """Wrap MCPServer.streamable_http_app() with loopback-only, Origin, and Bearer auth guards."""
    if not is_loopback_host(http_host):
        raise ValueError(
            f"Streamable HTTP server only permits loopback bind addresses (127.0.0.1, localhost, ::1); got {http_host!r}."
        )
    if not re.fullmatch(r"/[A-Za-z0-9_./-]*", streamable_http_path) or ".." in streamable_http_path.split(
        "/"
    ):
        raise ValueError("Invalid HTTP endpoint path.")
    origins = _normalize_origins(allowed_origins)
    hosts = ("127.0.0.1", "localhost", "[::1]")
    host_patterns = [pattern for host in hosts for pattern in (host, host + ":*")]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=host_patterns,
        allowed_origins=sorted(origins)
        or [f"{scheme}://{pattern}" for scheme in ("http", "https") for pattern in host_patterns],
    )
    # Reject accidental reuse of a developer-enabled stdio server for HTTP.
    try:
        mcp.remove_tool("sd_execute_python")
    except ToolError:
        pass
    inner = mcp.streamable_http_app(
        streamable_http_path=streamable_http_path,
        host=http_host,
        stateless_http=stateless_http,
        transport_security=security,
    )
    return MCPHttpSecurityMiddleware(
        inner,
        bearer_token=bearer_token,
        allowed_origins=origins,
    )
