"""Optional streamable HTTP transport (PG_MCP_TRANSPORT=http)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any, cast

from mcp import types
from mcp.server import ServerRequestContext
from mcp.server.context import CallNext, HandlerResult
from mcp.server.mcpserver import MCPServer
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


def _caller_tools(ctx: ServerRequestContext[Any, Any]) -> frozenset[str] | None:
    """The calling token's tools in HTTP mode, None outside an HTTP request (stdio)."""
    request = ctx.request
    if request is None:
        return None
    # the middleware sets this on every request it lets through; without it, show nothing
    return cast("frozenset[str]", (request.scope.get("state") or {}).get(TOOLS_STATE_KEY, frozenset()))


async def _tools_list_for_caller(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    """tools/list shows only the tools the calling bearer token may call; calls stay checked (403) by the middleware."""
    result = await call_next(ctx)
    if ctx.method != "tools/list":
        return result
    allowed = _caller_tools(ctx)
    if allowed is None:
        return result
    # the SDK looks a called tool's schema up in its own registry, not in this listing,
    # so one token's listing never hides a tool definition another token's call needs
    if isinstance(result, types.ListToolsResult):
        return result.model_copy(update={"tools": [t for t in result.tools if t.name in allowed]})
    # inner SDK middleware may already have serialized the result to its wire dict
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        tools = [t for t in result["tools"] if isinstance(t, dict) and t.get("name") in allowed]
        return {**result, "tools": tools}
    # an HTTP caller gets a listing filtered by its token or none at all
    return types.ListToolsResult(tools=[])


def filter_tools_list_per_token(mcp: MCPServer) -> None:
    """Register the tools/list filter once, as server middleware (it wraps every inbound request)."""
    if _tools_list_for_caller not in mcp.middleware:
        mcp.middleware.append(_tools_list_for_caller)


def build_app(mcp: MCPServer, tokens_json: str | None = None, clock: Callable[[], float] | None = None):
    """The MCP streamable HTTP app behind the bearer-token middleware and its rate limits."""
    raw = tokens_json if tokens_json is not None else os.getenv("PG_MCP_TOKENS")
    known = {t.name for t in mcp._tool_manager.list_tools()}
    entries = load_tokens(raw, known)
    per_token, per_client = rate_limit_settings()
    clock = clock or time.monotonic
    limits = RateLimits(RateLimiter(per_token, clock), RateLimiter(per_client, clock), AUDIT.write)

    allowed_hosts = [h.strip() for h in os.getenv("PG_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    transport_security = None  # unset: the SDK's loopback Host-header check (127.0.0.1, localhost, [::1])
    if allowed_hosts:
        # Host-header check against DNS rebinding, for binds other than loopback
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"https://{h}" for h in allowed_hosts] + [f"http://{h}" for h in allowed_hosts],
        )
    filter_tools_list_per_token(mcp)
    # Each POST stands alone: no server-side session to bind to a token. Every call builds a fresh
    # session manager (a session manager runs once).
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=transport_security)
    return BearerAuthMiddleware(app, entries, limits, AUDIT.write, frozenset(known))


def run_http(mcp: MCPServer) -> None:
    import uvicorn

    host, port = http_settings()
    app = build_app(mcp)
    # uvicorn's access log records method, path and status only, never headers.
    # proxy_headers off: uvicorn would otherwise take the client address from X-Forwarded-For
    # sent from 127.0.0.1, i.e. from any local client, and the per-address rate limit would
    # key on a value the client chooses
    uvicorn.run(app, host=host, port=port, log_level=os.getenv("PG_MCP_LOG_LEVEL", "info"),
                proxy_headers=False, forwarded_allow_ips="")
