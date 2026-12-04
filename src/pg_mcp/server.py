from __future__ import annotations

import asyncio
import atexit
import contextlib
import functools
import logging
import math
import os
import re
import time
from typing import NoReturn

import asyncpg
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from pg_mcp.audit import AuditLog, build_record, startup_check
from pg_mcp.output import truncate_utf8, untrusted_block
from pg_mcp.sql_guard import check_sql

log = logging.getLogger("pg_mcp")
# mcp 2.x logs a failed tool call's text (INFO) and an unexpected exception's traceback (ERROR) from this logger.
# A database error can quote a row value and a client-side asyncpg error a parameter value, and neither may
# reach the logs (SECURITY.md), so it is silenced, as mcp 1.x was; each failure still gets its audit record.
logging.getLogger("mcp.server.mcpserver.server").setLevel(logging.CRITICAL)


def _env(name: str, libpq_name: str, default: str) -> str:
    """PG_* wins, then the standard libpq variable (PGHOST, ...), then the default."""
    return os.getenv(name) or os.getenv(libpq_name) or default


SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


def _pg_config() -> dict:
    config: dict = {
        "host": _env("PG_HOST", "PGHOST", "localhost"),
        "port": int(_env("PG_PORT", "PGPORT", "5432")),
        "database": _env("PG_DATABASE", "PGDATABASE", "bookstore"),
        "user": _env("PG_USER", "PGUSER", "mcp_readonly"),
        "password": _env("PG_PASSWORD", "PGPASSWORD", "mcp_readonly"),
    }
    sslmode = _env("PG_SSLMODE", "PGSSLMODE", "")
    if sslmode:
        if sslmode not in SSL_MODES:
            raise ValueError(f"PG_SSLMODE must be one of {', '.join(SSL_MODES)}")
        # asyncpg reads PGSSLROOTCERT for verify-ca / verify-full
        config["ssl"] = sslmode
    return config


PG_CONFIG = _pg_config()

FLAG_ON = ("1", "true", "yes", "on")
FLAG_OFF = ("0", "false", "no", "off")


def _flag(name: str, default: bool) -> bool:
    """An on/off environment flag; unset or empty means the default, anything unknown is an error."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in FLAG_ON:
        return True
    if raw in FLAG_OFF:
        return False
    raise ValueError(f"{name} must be one of {', '.join(FLAG_ON + FLAG_OFF)}")


# On by default so the bookstore quick start keeps all three tools; set 0 for any other database
BOOKSTORE_TOOLS = _flag("PG_MCP_BOOKSTORE_TOOLS", True)

ROW_LIMIT_MAX = 500


def _row_limit() -> int:
    """QUERY_ROW_LIMIT: a whole number of at least 1, capped at ROW_LIMIT_MAX; unset or empty means 100.

    Zero or a negative number used to turn the cap off (the cursor loop never reached it),
    so anything below 1 stops startup instead of being clamped: a typo should not silently
    change what every query returns.
    """
    raw = (os.getenv("QUERY_ROW_LIMIT") or "").strip()
    if not raw:
        return 100
    if not re.fullmatch(r"[0-9]+", raw) or int(raw) < 1:
        raise ValueError(f"QUERY_ROW_LIMIT must be a whole number of at least 1 (values above {ROW_LIMIT_MAX} "
                         f"are capped at {ROW_LIMIT_MAX})")
    return min(int(raw), ROW_LIMIT_MAX)


ROW_LIMIT = _row_limit()
# Byte cap on every tool response, including the untrusted-data fence
MAX_BYTES = max(int(os.getenv("QUERY_MAX_BYTES", "200000")), 1024)

AUDIT = AuditLog()
AUDIT_FAILED = "Error: the audit record could not be written, so the result is withheld."
# MCPServer puts this in front of a raised tool error before the agent sees it, so
# an error response budgets for it to stay within MAX_BYTES
TOOL_ERROR_PREFIX = "Error executing tool {}: "

# Pool size: stdio serves one agent, HTTP serves many (docs/load/concurrency-2026-11-28.md)
POOL_MAX_DEFAULT = {"stdio": 5, "http": 10}
POOL_MAX_LIMIT = 50
POOL_ACQUIRE_TIMEOUT_DEFAULT_S = 10.0
POOL_BUSY = "Error: the server is busy, no database connection became free in time. Try again shortly."


def _int_setting(name: str, default: int, low: int, high: int) -> int:
    """A whole number from low to high; unset or empty means the default, anything else is an error."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    if not re.fullmatch(r"[0-9]+", raw) or not low <= int(raw) <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return int(raw)


# Postgres reads statement_timeout = 0 as "no timeout", so the floor is 1 ms; the top is its int range.
# Like QUERY_ROW_LIMIT, a bad value stops startup instead of running every tool without a time bound.
STATEMENT_TIMEOUT_MAX_MS = 2_147_483_647
STATEMENT_TIMEOUT_MS = _int_setting("STATEMENT_TIMEOUT_MS", 5000, 1, STATEMENT_TIMEOUT_MAX_MS)


def _pool_config() -> tuple[int, int, float]:
    """(min size, max size, acquire timeout in seconds) from PG_MCP_POOL_*; the max default depends on the transport."""
    transport = "http" if os.getenv("PG_MCP_TRANSPORT") == "http" else "stdio"
    max_size = _int_setting("PG_MCP_POOL_MAX", POOL_MAX_DEFAULT[transport], 1, POOL_MAX_LIMIT)
    min_size = _int_setting("PG_MCP_POOL_MIN", 1, 0, POOL_MAX_LIMIT)
    if min_size > max_size:
        raise ValueError(f"PG_MCP_POOL_MIN ({min_size}) must not exceed PG_MCP_POOL_MAX ({max_size})")

    raw = (os.getenv("PG_MCP_POOL_ACQUIRE_TIMEOUT_S") or "").strip()
    timeout = POOL_ACQUIRE_TIMEOUT_DEFAULT_S
    if raw:
        try:
            timeout = float(raw)
        except ValueError:
            timeout = math.nan
        # a positive, finite wait: never queue forever
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError("PG_MCP_POOL_ACQUIRE_TIMEOUT_S must be a number of seconds greater than 0")
    return min_size, max_size, timeout


POOL_MIN_SIZE, POOL_MAX_SIZE, POOL_ACQUIRE_TIMEOUT_S = _pool_config()

BLOCKED_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|COPY|EXECUTE)\b",
    re.IGNORECASE,
)

_pool: asyncpg.Pool | None = None
_pool_lock: asyncio.Lock | None = None
_pool_lock_loop: asyncio.AbstractEventLoop | None = None


class PoolTimeout(Exception):
    """No pooled connection became free within POOL_ACQUIRE_TIMEOUT_S."""


class Refusal(str):
    """The text of a refused call or a withheld result ("Error: ..."). A Python caller gets the
    text; over MCP the result is marked isError: true (_mcp_tool), like a database error, so an
    agent that branches on isError never takes a refused write or a withheld result for a success."""


class QueryError(ToolError):
    """A database error, with the server message fenced as untrusted data."""

    def __init__(self, message: str, sqlstate: str | None):
        super().__init__(message)
        self.sqlstate = sqlstate


def _caller(ctx: Context | None) -> str:
    """Token ID in HTTP mode (set by the auth middleware), "stdio" otherwise."""
    if ctx is None:
        return "stdio"
    try:
        request = ctx.request_context.request
    except (ValueError, LookupError, AttributeError):
        return "stdio"
    if request is None:
        return "stdio"
    state = request.scope.get("state") or {}
    return str(state.get("pg_mcp_token_id") or "http:unknown")


class _Call:
    """One tool call: shapes the response and writes its audit record."""

    def __init__(self, tool: str, sql: str | None, param_count: int, ctx: Context | None):
        self.tool = tool
        self.sql = sql
        self.param_count = param_count
        self.ctx = ctx
        self.started = time.perf_counter()
        self.recorded = False

    def _audit(self, outcome: str, text: str, rows: int = 0, sqlstate: str | None = None) -> bool:
        self.recorded = True
        record = build_record(
            tool=self.tool,
            sql=self.sql,
            param_count=self.param_count,
            rows=rows,
            output_bytes=len(text.encode("utf-8")),
            duration_ms=(time.perf_counter() - self.started) * 1000,
            outcome=outcome,
            caller=_caller(self.ctx),
            sqlstate=sqlstate,
        )
        try:
            AUDIT.write(record)
        except (OSError, ValueError) as exc:
            log.error("audit write failed: %s", exc.__class__.__name__)
            return False
        return True

    def refuse(self, text: str) -> Refusal:
        return Refusal(text if self._audit("refused", text) else AUDIT_FAILED)

    def ok(self, body: str, rows: int, from_db: bool = True) -> str:
        text = untrusted_block(body, MAX_BYTES) if from_db else truncate_utf8(body, MAX_BYTES)
        return text if self._audit("ok", text, rows) else Refusal(AUDIT_FAILED)

    def cancelled(self) -> None:
        """The caller went away first (client timeout, MCP cancel): record it, unless already recorded."""
        if not self.recorded:
            self._audit("cancelled", "")

    def fail(self, exc: Exception) -> NoReturn:
        if isinstance(exc, PoolTimeout):
            # overload: a fixed message, nothing about the pool or the database
            self._audit("pool_timeout", POOL_BUSY)
            raise ToolError(POOL_BUSY) from None
        if isinstance(exc, asyncpg.PostgresError):
            sqlstate = getattr(exc, "sqlstate", None)
            # Postgres messages can quote row values (a 300 kB bad value comes back whole),
            # so they are fenced and cut to fit MAX_BYTES together with both prefixes
            head = f"Error: database error {sqlstate}\n"
            budget = MAX_BYTES - len(head.encode("utf-8")) - len(TOOL_ERROR_PREFIX.format(self.tool).encode("utf-8"))
            text = head + untrusted_block(str(exc), budget)
            self._audit("error", text, sqlstate=sqlstate)
            raise QueryError(text, sqlstate) from None
        self._audit("error", f"Error: {exc.__class__.__name__}")
        raise exc


def _pool_creation_lock() -> asyncio.Lock:
    """One lock per event loop: an asyncio.Lock cannot be shared across loops."""
    global _pool_lock, _pool_lock_loop
    loop = asyncio.get_running_loop()
    if _pool_lock is None or _pool_lock_loop is not loop:
        _pool_lock, _pool_lock_loop = asyncio.Lock(), loop
    return _pool_lock


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        # Without the lock, N concurrent first calls each saw None and each opened a pool:
        # N x POOL_MAX_SIZE connections, leaked for the life of the process (docs/load/)
        async with _pool_creation_lock():
            if _pool is None:
                _pool = await asyncpg.create_pool(**PG_CONFIG, min_size=POOL_MIN_SIZE, max_size=POOL_MAX_SIZE)
    return _pool


class _Pooled:
    """`async with _Pooled() as conn`: a pooled connection, or PoolTimeout after POOL_ACQUIRE_TIMEOUT_S."""

    async def __aenter__(self):
        pool = await get_pool()
        self._acquire = pool.acquire(timeout=POOL_ACQUIRE_TIMEOUT_S)
        try:
            return await self._acquire.__aenter__()
        except asyncio.TimeoutError:
            # only the wait for a connection; a timeout inside the call is not caught here
            raise PoolTimeout() from None

    async def __aexit__(self, *exc):
        return await self._acquire.__aexit__(*exc)


@contextlib.asynccontextmanager
async def _read_only(conn):
    """Every tool's SQL runs here: a READ ONLY transaction with STATEMENT_TIMEOUT_MS, so Postgres
    itself rejects writes and long runs, whether the SQL came from the agent or from the server."""
    async with conn.transaction(readonly=True):
        await conn.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
        yield


TABLES_SQL = """
    SELECT t.table_name,
           (xpath('/row/count/text()',
             query_to_xml(format('SELECT count(*) FROM %I', t.table_name), false, true, ''))
           )[1]::text::bigint AS row_count
    FROM information_schema.tables t
    WHERE t.table_schema = 'public'
      AND t.table_type = 'BASE TABLE'
    ORDER BY t.table_name
"""

COLUMNS_SQL = """
    SELECT column_name, data_type, is_nullable, column_default
    FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = $1
    ORDER BY ordinal_position
"""

# pg_catalog, not information_schema: information_schema.table_constraints only
# lists tables where the role holds a privilege beyond SELECT, so a SELECT-only
# role saw no constraints at all. has_table_privilege keeps the visibility rule
# of COLUMNS_SQL: a table the role cannot SELECT describes nothing.
# One row per key column; a foreign key column pairs with the referenced column
# at the same position. CHECK rows carry the definition from pg_get_constraintdef.
CONSTRAINTS_SQL = """
    SELECT con.conname AS constraint_name,
           CASE con.contype
             WHEN 'p' THEN 'PRIMARY KEY'
             WHEN 'f' THEN 'FOREIGN KEY'
             WHEN 'u' THEN 'UNIQUE'
             WHEN 'c' THEN 'CHECK'
           END AS constraint_type,
           a.attname AS column_name,
           ft.relname AS foreign_table,
           fa.attname AS foreign_column,
           CASE WHEN con.contype = 'c' THEN pg_catalog.pg_get_constraintdef(con.oid) END AS check_clause
    FROM pg_catalog.pg_constraint con
    JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, pos)
    JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
    LEFT JOIN pg_catalog.pg_class ft ON ft.oid = con.confrelid
    LEFT JOIN pg_catalog.pg_attribute fa
      ON fa.attrelid = con.confrelid AND fa.attnum = con.confkey[k.pos]
    WHERE n.nspname = 'public' AND c.relname = $1
      AND con.contype IN ('p', 'f', 'u', 'c')
      AND pg_catalog.has_table_privilege(c.oid, 'SELECT')
    ORDER BY constraint_type, a.attname, con.conname
"""


# -- inspect_schema ----------------------------------------------------------
# What it does: lists the tables the role can see, or describes one table's columns and constraints.
# Catch it:     "How does an agent learn the schema without being able to read tables it should not?"
# Card:         docs/cards/inspect-schema.md
async def inspect_schema(table_name: str | None = None, ctx: Context | None = None) -> str:
    """Inspect the database schema.

    Without arguments, lists all tables and their row counts.
    With a table_name, returns columns, types, nullability, defaults,
    and constraints for that table.
    """
    call = _Call("inspect_schema", TABLES_SQL if table_name is None else COLUMNS_SQL, int(table_name is not None), ctx)
    try:
        # STEP: catalog queries the server wrote; the table name is only ever a bound $1,
        # and they run read-only under the statement timeout like agent SQL
        async with _Pooled() as conn, _read_only(conn):
            # DECISION: no table name -> list tables (information_schema hides ungranted ones)
            if table_name is None:
                rows = await conn.fetch(TABLES_SQL)
                lines = ["Tables in database:\n"]
                for r in rows:
                    lines.append(f"  {r['table_name']} ({r['row_count']} rows)")
                return call.ok("\n".join(lines), rows=len(rows))

            cols = await conn.fetch(COLUMNS_SQL, table_name)
            # DECISION: no visible columns -> same answer for missing and ungranted tables
            if not cols:
                return call.ok(f"Table '{table_name}' not found.", rows=0, from_db=False)
            constraints = await conn.fetch(CONSTRAINTS_SQL, table_name)
    except asyncio.CancelledError:
        call.cancelled()
        raise
    except Exception as exc:
        call.fail(exc)

    # LOOP: one line per column, then one per constraint
    lines = [f"Table: {table_name}\n", "Columns:"]
    for c in cols:
        nullable = "NULL" if c["is_nullable"] == "YES" else "NOT NULL"
        default = f" DEFAULT {c['column_default']}" if c["column_default"] else ""
        lines.append(f"  {c['column_name']}: {c['data_type']} {nullable}{default}")

    if constraints:
        lines.append("\nConstraints:")
        for c in constraints:
            detail = c.get("check_clause") or c["constraint_type"]
            if c["foreign_table"]:
                detail += f" -> {c['foreign_table']}({c['foreign_column']})"
            lines.append(f"  {c['column_name']}: {detail} ({c['constraint_name']})")

    # RETURN: fenced as untrusted data (names and defaults come from the database)
    return call.ok("\n".join(lines), rows=len(cols))


# -- query -------------------------------------------------------------------
# What it does: runs one agent-written SELECT and returns at most ROW_LIMIT rows and MAX_BYTES bytes.
# Catch it:     "How do you let an agent query a database without letting it write?"
# Card:         docs/cards/query.md
async def query(
    sql: str,
    params: list[str | int | float | bool | None] | None = None,
    ctx: Context | None = None,
) -> str:
    """Execute a read-only SQL query against the database.

    Safety: the query must parse as exactly one SELECT (or WITH ... SELECT)
    and runs inside a READ ONLY transaction with a statement timeout.
    DDL and DML keywords are rejected. Results are capped by rows and bytes,
    and are returned inside an untrusted-data block.

    Args:
        sql: A SELECT query. Must not contain INSERT, UPDATE, DELETE,
             DROP, ALTER, CREATE, TRUNCATE, GRANT, REVOKE, COPY, or EXECUTE.
             Use $1, $2, ... for parameter placeholders.
        params: Optional list of parameter values matching the $N placeholders.
    """
    call = _Call("query", sql, len(params or []), ctx)

    # DECISION: a write keyword anywhere -> refuse before touching the database
    if BLOCKED_KEYWORDS.search(sql):
        return call.refuse("Error: only SELECT queries are allowed. DDL/DML statements are blocked.")

    # DECISION: the parser must see exactly one SELECT with no writes inside
    reason = check_sql(sql)
    if reason is not None:
        return call.refuse(f"Error: query refused: {reason}.")

    try:
        async with _Pooled() as conn:
            # STEP: read-only transaction + timeout, so Postgres itself rejects writes and long runs
            async with _read_only(conn):
                # LOOP: read from a cursor and stop at the row cap or the byte cap; the agent's
                # SQL is never wrapped in a string, so a trailing comment cannot remove the limit
                columns: list[str] = []
                lines: list[str] = []
                size = 0
                truncated = ""
                async for row in conn.cursor(sql, *(params or []), prefetch=ROW_LIMIT + 1):
                    if len(lines) == ROW_LIMIT:
                        truncated = f"{ROW_LIMIT} row limit"
                        break
                    if not columns:
                        columns = list(row.keys())
                    line = "\t".join(str(v) for v in row.values())
                    size += len(line.encode("utf-8")) + 1
                    if size > MAX_BYTES and lines:
                        truncated = f"{MAX_BYTES} byte limit"
                        break
                    lines.append(line)
    except asyncio.CancelledError:
        call.cancelled()
        raise
    except Exception as exc:
        call.fail(exc)

    # DECISION: nothing came back
    if not lines:
        return call.ok("Query returned no rows.", rows=0, from_db=False)

    # RETURN: tab-separated table + row-count footer, fenced as untrusted data
    return call.ok(_format_rows(columns, lines, truncated), rows=len(lines))


def _format_rows(columns: list[str], lines: list[str], truncated: str) -> str:
    """Render rows as a tab-separated table with a row-count footer."""
    footer = f"\n({len(lines)} row{'s' if len(lines) != 1 else ''})"
    if truncated:
        footer += f" [truncated at {truncated}]"
    return "\n".join(["\t".join(columns), *lines, footer])


# -- search_books ------------------------------------------------------------
# What it does: a fixed, parameterized search across title, author and genre.
# Catch it:     "How do you take free text from an agent into SQL without injection or wildcard tricks?"
# Card:         docs/cards/search-books.md
async def search_books(
    search_term: str,
    min_rating: float | None = None,
    in_stock: bool | None = None,
    limit: int = 10,
    ctx: Context | None = None,
) -> str:
    """Search for books by title, author name, or genre.

    Uses case-insensitive pattern matching across title, author name,
    and genre name. Results can be filtered by minimum rating and
    stock availability.

    Args:
        search_term: Text to search for in book title, author name, or genre.
        min_rating: Optional minimum rating filter (0.0 to 5.0).
        in_stock: Optional filter for stock availability.
        limit: Maximum number of results (default 10, max 50).
    """
    # STEP: clamp the limit and escape LIKE wildcards so % and _ match literally
    limit = min(max(1, limit), 50)
    escaped = search_term.replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"

    conditions = [
        "(b.title ILIKE $1 OR a.name ILIKE $1 OR g.name ILIKE $1)"
    ]
    params: list[str | float | bool] = [pattern]
    idx = 2

    # DECISION: each optional filter adds a placeholder, never a value, to the SQL text
    if min_rating is not None:
        conditions.append(f"b.rating >= ${idx}")
        params.append(min_rating)
        idx += 1

    if in_stock is not None:
        conditions.append(f"b.in_stock = ${idx}")
        params.append(in_stock)
        idx += 1

    where = " AND ".join(conditions)

    sql = f"""
        SELECT b.title, a.name AS author, g.name AS genre,
               b.published_year, b.pages, b.price,
               b.rating, b.in_stock, b.isbn
        FROM books b
        JOIN authors a ON a.id = b.author_id
        JOIN genres g ON g.id = b.genre_id
        WHERE {where}
        ORDER BY b.rating DESC
        LIMIT ${idx}
    """
    params.append(limit)

    # STEP: values travel as bind parameters, read-only under the statement timeout
    call = _Call("search_books", sql, len(params), ctx)
    try:
        async with _Pooled() as conn, _read_only(conn):
            rows = await conn.fetch(sql, *params)
    except asyncio.CancelledError:
        call.cancelled()
        raise
    except Exception as exc:
        call.fail(exc)

    if not rows:
        return call.ok(f"No books found matching '{search_term}'.", rows=0, from_db=False)

    # LOOP: one readable block per book
    lines = []
    for r in rows:
        stock = "In stock" if r["in_stock"] else "Out of stock"
        lines.append(
            f"- {r['title']} by {r['author']} ({r['published_year']})\n"
            f"  Genre: {r['genre']} | {r['pages']}pp | ${r['price']} | "
            f"Rating: {r['rating']}/5 | {stock}\n"
            f"  ISBN: {r['isbn']}"
        )

    # RETURN: fenced as untrusted data
    body = f"Found {len(rows)} result{'s' if len(rows) != 1 else ''}:\n\n" + "\n\n".join(lines)
    return call.ok(body, rows=len(rows))


@functools.cache  # one wrapper per tool, so every build_mcp registers the same function object
def _mcp_tool(fn):
    """The tool as registered with MCPServer: same name, signature and description, but a Refusal
    comes back as an MCP error result (isError: true) with its text unchanged, starting "Error:".
    Raising ToolError would also set isError, but MCPServer would put "Error executing tool ..."
    in front of the text."""

    @functools.wraps(fn)
    async def tool(*args, **kwargs):
        out = await fn(*args, **kwargs)
        if isinstance(out, Refusal):
            # structuredContent matches the {"result": str} output schema MCPServer derives from `-> str`
            return CallToolResult(content=[TextContent(type="text", text=str(out))],
                                  structured_content={"result": str(out)}, is_error=True)
        return out

    return tool


# -- build_mcp ---------------------------------------------------------------
# What it does: builds the MCP server with the generic tools, plus search_books only when asked.
# Catch it:     "How does one server work on any Postgres without exposing tools that assume one schema?"
# Card:         docs/cards/build-mcp.md
def build_mcp(bookstore_tools: bool) -> MCPServer:
    """The MCP server: inspect_schema and query always, search_books only for the bookstore schema."""
    server = MCPServer(
        "pg-mcp-server",
        instructions="Read-only PostgreSQL tools for AI agents",
        # mcp 2.x serves subscriptions/listen by default: an open-ended stream per request, outside the
        # per-minute rate limit and the audit log. Nothing here changes at run time, so it is off.
        subscriptions=False,
    )
    # STEP: the generic tools ask the catalog and run agent SQL, so they fit any schema
    server.add_tool(_mcp_tool(inspect_schema))
    server.add_tool(_mcp_tool(query))
    # DECISION: search_books names books, authors and genres -> register it only for the bookstore
    if bookstore_tools:
        server.add_tool(_mcp_tool(search_books))
    # RETURN: an unregistered tool is absent from tools/list, and HTTP tokens naming it fail at startup
    return server


mcp = build_mcp(BOOKSTORE_TOOLS)


async def close_pool():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def _shutdown_pool():
    if _pool is not None:
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(close_pool())
            else:
                loop.run_until_complete(close_pool())
        except RuntimeError:
            pass


atexit.register(_shutdown_pool)


def main():
    # bad audit settings stop startup; an unset signing key is one warning here, not one per record
    startup_check()
    transport = os.getenv("PG_MCP_TRANSPORT", "stdio")
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "http":
        from pg_mcp.http_app import run_http

        run_http(mcp)
    else:
        raise SystemExit("PG_MCP_TRANSPORT must be 'stdio' or 'http'")


if __name__ == "__main__":
    main()
