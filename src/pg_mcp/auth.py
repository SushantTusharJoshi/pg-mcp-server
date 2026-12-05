"""Static bearer tokens for the optional HTTP transport.

This is a deliberate simplification. The MCP specification describes
OAuth 2.1-based authorization for HTTP transports (authorization server,
protected resource metadata, audience-bound access tokens). Here each client
gets a long random token; the server stores only its sha256 and the tools it
may call. Tokens never appear in logs, the audit file, or error responses.

PG_MCP_TOKENS (JSON):
    {"<token_id>": {"sha256": "<64 hex chars>", "tools": ["query", "inspect_schema"]}}
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from pg_mcp.audit import UNKNOWN_TOOL, build_http_refused_record, build_rate_limited_record
from pg_mcp.ratelimit import RateLimits

log = logging.getLogger("pg_mcp")

STATE_KEY = "pg_mcp_token_id"
# the calling token's tools, so tools/list can show only those (http_app.py)
TOOLS_STATE_KEY = "pg_mcp_token_tools"
MAX_BODY_BYTES = 1_000_000


@dataclass(frozen=True)
class TokenEntry:
    token_id: str
    digest: bytes
    tools: frozenset[str]


def hash_token(token: str) -> str:
    """The value to put in PG_MCP_TOKENS for a given token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_tokens(raw: str | None, known_tools: set[str]) -> list[TokenEntry]:
    """Parse PG_MCP_TOKENS. Raises ValueError on anything malformed."""
    if not raw:
        raise ValueError("PG_MCP_TOKENS is required in HTTP mode")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("PG_MCP_TOKENS is not valid JSON") from None
    if not isinstance(data, dict) or not data:
        raise ValueError("PG_MCP_TOKENS must be a non-empty JSON object")

    entries = []
    for token_id, spec in data.items():
        if not isinstance(spec, dict):
            raise ValueError(f"token {token_id!r}: expected an object")
        digest_hex = str(spec.get("sha256", "")).lower()
        if len(digest_hex) != 64 or any(c not in "0123456789abcdef" for c in digest_hex):
            raise ValueError(f"token {token_id!r}: sha256 must be 64 hex characters (store the hash, not the token)")
        tools = spec.get("tools")
        if not isinstance(tools, list) or not tools:
            raise ValueError(f"token {token_id!r}: tools must be a non-empty list")
        unknown = set(tools) - known_tools
        if unknown:
            raise ValueError(f"token {token_id!r}: unknown tools {sorted(unknown)}")
        entries.append(TokenEntry(str(token_id), bytes.fromhex(digest_hex), frozenset(tools)))
    return entries


def verify_token(presented: str, entries: list[TokenEntry]) -> TokenEntry | None:
    digest = hashlib.sha256(presented.encode("utf-8")).digest()
    match = None
    for entry in entries:
        # compare against every entry, constant time, no early exit
        if hmac.compare_digest(digest, entry.digest):
            match = entry
    return match


def _bearer(headers: Headers) -> str | None:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _called_tools(body: bytes) -> list[str] | None:
    """Tool names in tools/call messages; None if the body is not clean JSON."""
    try:
        message = json.loads(body, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, UnicodeDecodeError):
        return None
    messages = message if isinstance(message, list) else [message]
    names = []
    for m in messages:
        if isinstance(m, dict) and m.get("method") == "tools/call":
            params = m.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            names.append(name if isinstance(name, str) else "")
    return names


def _error(status: int, message: str, headers: dict | None = None) -> JSONResponse:
    if status == 401:
        headers = {"WWW-Authenticate": 'Bearer realm="pg-mcp-server"'}
    return JSONResponse({"error": message}, status_code=status, headers=headers)


def _client_address(scope) -> str:
    """The TCP peer. Behind a proxy this is the proxy. X-Forwarded-For is not trusted (anyone can send it):
    run_http starts uvicorn with proxy_headers=False, so the ASGI client is never taken from a header."""
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


# -- auth check --------------------------------------------------------------
# What it does: lets an HTTP request through only with a known token and only to that token's tools.
# Catch it:     "How do you check an API token without leaking it through timing or logs?"
# Card:         docs/cards/auth-check.md
class BearerAuthMiddleware:
    """429 over the rate limit, 401 without a valid token, 403 for a tool the token may not call.

    Each 429, 401 and 403 writes an audit record (`audit`, normally AuditLog.write); the token never.
    """

    def __init__(self, app, entries: list[TokenEntry], limits: RateLimits | None = None,
                 audit: Callable[[dict], None] | None = None, known_tools: frozenset[str] = frozenset()):
        self.app = app
        self.entries = entries
        self.limits = limits
        self.audit = audit
        # registered tool names: a 403 record names only these, other names become UNKNOWN_TOOL
        self.known_tools = known_tools

    def _write_refused(self, outcome: str, caller: str, client: str | None = None,
                       denied: list[str] | None = None) -> None:
        """The audit record of a 401 or 403. Nothing is withheld on a refusal, so a failed write
        is logged and the refusal still goes out, as for a 429."""
        if self.audit is None:
            return
        try:
            self.audit(build_http_refused_record(outcome=outcome, caller=caller, client=client, denied=denied))
        except (OSError, ValueError) as exc:
            log.error("audit write failed: %s", exc.__class__.__name__)

    def _write_counts(self, counts, per_token: bool) -> None:
        """One rate_limited audit record per (key, 429s); keys are token IDs or client addresses."""
        limits = self.limits
        if limits is None:  # only called with limits set
            return
        for key, rejected in counts:
            caller, client = (key, None) if per_token else ("unauthenticated", key)
            # nothing is withheld on a 429, so a failed write is logged and the 429 still goes out
            try:
                limits.audit(build_rate_limited_record(caller=caller, client=client, rejected=rejected))
            except (OSError, ValueError) as exc:
                log.error("audit write failed: %s", exc.__class__.__name__)

    async def _over_limit(self, scope, receive, send, entry: TokenEntry | None) -> bool:
        """Send 429 with Retry-After and return True when the token (or, without one, the client address) is over."""
        limits = self.limits
        if limits is None:  # only called with limits set
            return False
        if entry is not None:
            decision = limits.per_token.check(entry.token_id)
        else:
            decision = limits.per_client.check(_client_address(scope))
        self._write_counts(decision.flush, per_token=entry is not None)
        if not decision.retry_after:
            return False
        await _error(429, "rate limit exceeded, retry later", {"Retry-After": str(decision.retry_after)})(
            scope, receive, send
        )
        return True

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" and self.limits is not None:
            # at shutdown, write the 429 counts that were not written yet
            async def receive_and_flush():
                message = await receive()
                if message["type"] == "lifespan.shutdown":
                    self._write_counts(self.limits.per_token.drain(), per_token=True)
                    self._write_counts(self.limits.per_client.drain(), per_token=False)
                return message

            await self.app(scope, receive_and_flush, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # STEP: hash the presented token and compare with every stored hash
        presented = _bearer(Headers(scope=scope))
        entry = verify_token(presented, self.entries) if presented else None
        # DECISION: over the token's rate, or the client address's rate without a valid token -> 429
        if self.limits is not None and await self._over_limit(scope, receive, send, entry):
            return
        # DECISION: no match -> 401, and the token is never logged or echoed
        if entry is None:
            # the body is not read before authentication, so the record cannot name a tool
            self._write_refused("unauthorized", "unauthenticated", client=_client_address(scope))
            await _error(401, "missing or invalid bearer token")(scope, receive, send)
            return

        # LOOP: buffer the body (capped) so the tool names can be read before the app sees it
        body = b""
        if scope.get("method") == "POST":
            more = True
            while more:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body += message.get("body", b"")
                more = message.get("more_body", False)
                if len(body) > MAX_BODY_BYTES:
                    await _error(413, "request body too large")(scope, receive, send)
                    return
            tools = _called_tools(body)
            if tools is None:
                await _error(400, "request body must be JSON without duplicate keys")(scope, receive, send)
                return
            # DECISION: any tools/call outside the token's list -> 403
            denied = sorted({t for t in tools if t not in entry.tools})
            if denied:
                names = sorted({t if t in self.known_tools else UNKNOWN_TOOL for t in denied})
                self._write_refused("forbidden", entry.token_id, denied=names)
                # the reply names the same tools as the record, so client-chosen text is never echoed back
                await _error(403, f"token {entry.token_id!r} may not call {', '.join(names)}")(scope, receive, send)
                return

        # RETURN: pass the request on with the token ID for the audit record and its tools for tools/list
        state = scope.setdefault("state", {})
        state[STATE_KEY] = entry.token_id
        state[TOOLS_STATE_KEY] = entry.tools
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
