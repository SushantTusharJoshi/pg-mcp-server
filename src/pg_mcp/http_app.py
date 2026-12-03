"""Optional streamable HTTP transport (PG_MCP_TRANSPORT=http)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import cast

from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from pg_mcp.auth import TOOLS_STATE_KEY, BearerAuthMiddleware, load_tokens
from pg_mcp.ratelimit import RateLimiter, RateLimits
from pg_mcp.server import AUDIT, _int_setting

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
# requests per minute: per bearer token, and per client address for requests without a valid token
RATE_LIMIT_DEFAULT_PER_MIN = 120
RATE_LIMIT_UNAUTH_DEFAULT_PER_MIN = 10
RATE_LIMIT_MAX_PER_MIN = 100_000


def http_settings() -> tuple[str, int]:
    return os.getenv("PG_MCP_HTTP_HOST", DEFAULT_HOST), int(os.getenv("PG_MCP_HTTP_PORT", str(DEFAULT_PORT)))


def rate_limit_settings() -> tuple[int, int]:
    """(per token, per client address without a valid token), requests per minute; bad values stop startup."""
    return (
        _int_setting("PG_MCP_RATE_LIMIT_PER_MIN", RATE_LIMIT_DEFAULT_PER_MIN, 1, RATE_LIMIT_MAX_PER_MIN),
        _int_setting("PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN", RATE_LIMIT_UNAUTH_DEFAULT_PER_MIN, 1, RATE_LIMIT_MAX_PER_MIN),
    )


def _caller_tools(mcp: FastMCP) -> frozenset[str] | None:
    """The calling token's tools in HTTP mode, None outside an HTTP request (stdio)."""
    try:
        request = mcp._mcp_server.request_context.request
    except LookupError:
        return None
    if request is None:
        return None
    # the middleware sets this on every request it lets through; without it, show nothing
    return cast("frozenset[str]", (request.scope.get("state") or {}).get(TOOLS_STATE_KEY, frozenset()))


def filter_tools_list_per_token(mcp: FastMCP) -> None:
    """tools/list shows only the tools the calling bearer token may call; calls stay checked (403) by the middleware."""

    async def list_tools_for_caller() -> types.ListToolsResult:
        tools = await mcp.list_tools()
        allowed = _caller_tools(mcp)
        if allowed is not None:
            tools = [t for t in tools if t.name in allowed]
        # a ListToolsResult (not a bare list) adds to the SDK's tool cache instead of replacing it,
        # so one token's listing never hides a tool definition another token's call looks up
        return types.ListToolsResult(tools=tools)

    mcp._mcp_server.list_tools()(list_tools_for_caller)


def build_app(mcp: FastMCP, tokens_json: str | None = None, clock: Callable[[], float] | None = None):
    """The FastMCP streamable HTTP app behind the bearer-token middleware and its rate limits."""
    raw = tokens_json if tokens_json is not None else os.getenv("PG_MCP_TOKENS")
    known = {t.name for t in mcp._tool_manager.list_tools()}
    entries = load_tokens(raw, known)
    per_token, per_client = rate_limit_settings()
    clock = clock or time.monotonic
    limits = RateLimits(RateLimiter(per_token, clock), RateLimiter(per_client, clock), AUDIT.write)

    # Each POST stands alone: no server-side session to bind to a token.
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    allowed_hosts = [h.strip() for h in os.getenv("PG_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if allowed_hosts:
        # Host-header check against DNS rebinding, for binds other than loopback
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"https://{h}" for h in allowed_hosts] + [f"http://{h}" for h in allowed_hosts],
        )
    filter_tools_list_per_token(mcp)
    mcp._session_manager = None  # a session manager runs once; build a fresh one per app
    return BearerAuthMiddleware(mcp.streamable_http_app(), entries, limits, AUDIT.write, frozenset(known))


def run_http(mcp: FastMCP) -> None:
    import uvicorn

    host, port = http_settings()
    app = build_app(mcp)
    # uvicorn's access log records method, path and status only, never headers.
    # proxy_headers off: uvicorn would otherwise take the client address from X-Forwarded-For
    # sent from 127.0.0.1, i.e. from any local client, and the per-address rate limit would
    # key on a value the client chooses
    uvicorn.run(app, host=host, port=port, log_level=os.getenv("PG_MCP_LOG_LEVEL", "info"),
                proxy_headers=False, forwarded_allow_ips="")
