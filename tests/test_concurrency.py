"""Regressions from the concurrency stress test (docs/load/concurrency-2026-11-28.md).

1. Concurrent first calls each opened their own pool (N x 5 connections, leaked).
2. A call cancelled mid-flight (client timeout, MCP cancel) left no audit record.
3. A database error quoting a huge value came back over QUERY_MAX_BYTES.
4. Callers beyond the pool waited for a connection with no bound (now PG_MCP_POOL_ACQUIRE_TIMEOUT_S).
"""

import asyncio
import json

import asyncpg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pg_mcp import server
from tests import fakes


@pytest.fixture
def fresh_pool(monkeypatch):
    """A cold server: no pool yet, and asyncpg.create_pool replaced by a slow fake that counts calls."""
    created = []

    async def slow_create_pool(**kwargs):
        await asyncio.sleep(0.01)  # a real create_pool awaits the first connection
        pool = object()
        created.append((pool, kwargs))
        return pool

    monkeypatch.setattr(server, "_pool", None)
    monkeypatch.setattr(server.asyncpg, "create_pool", slow_create_pool)
    return created


def test_concurrent_first_calls_share_one_pool(fresh_pool):
    async def burst():
        return await asyncio.gather(*[server.get_pool() for _ in range(50)])

    pools = asyncio.run(burst())
    assert len(fresh_pool) == 1
    assert all(p is pools[0] for p in pools)
    assert fresh_pool[0][1]["min_size"] == server.POOL_MIN_SIZE
    assert fresh_pool[0][1]["max_size"] == server.POOL_MAX_SIZE


def test_pool_lock_works_on_a_new_event_loop(fresh_pool, monkeypatch):
    """Tests and the integration helpers run each call on a fresh loop; the lock must follow."""
    for _ in range(2):
        monkeypatch.setattr(server, "_pool", None)

        async def burst():
            return await asyncio.gather(*[server.get_pool() for _ in range(5)])

        asyncio.run(burst())
    assert len(fresh_pool) == 2


class _Blocking(fakes.Conn):
    """Every database call waits until cancelled."""

    def cursor(self, sql, *args, prefetch=None):
        conn = self

        class _Cur:
            def __aiter__(self):
                return self

            async def __anext__(self):
                conn.calls.append((sql, args))
                await asyncio.Event().wait()

        return _Cur()

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        await asyncio.Event().wait()


CALLS = {
    "query": lambda: server.query("SELECT title FROM books WHERE isbn = 'canary-123'"),
    "inspect_schema": lambda: server.inspect_schema(),
    "search_books": lambda: server.search_books("canary-123"),
}


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_cancelled_call_is_audited(tool, monkeypatch, _audit_to_tmp):
    conn = fakes.install(monkeypatch, server, _Blocking())

    async def cancel_mid_call():
        task = asyncio.create_task(CALLS[tool]())
        while not conn.calls:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_mid_call())
    records = _records(_audit_to_tmp)
    assert [r["outcome"] for r in records] == ["cancelled"]
    assert records[0]["tool"] == tool
    assert "canary-123" not in _audit_to_tmp.read_text()


def test_cancel_during_release_writes_one_record(monkeypatch, _audit_to_tmp):
    """inspect_schema records "ok" inside the acquire block; a cancel while releasing must not add a second line."""

    class SlowRelease(fakes.Acquire):
        async def __aexit__(self, *exc):
            self.conn.releasing.set()
            await asyncio.Event().wait()

    conn = fakes.Conn(fetch_rows={"information_schema.tables": [{"table_name": "books", "row_count": 20}]})

    class Pool:
        def acquire(self, timeout=None):
            return SlowRelease(conn)

    async def fake_get_pool():
        return Pool()

    monkeypatch.setattr(server, "get_pool", fake_get_pool)

    async def go():
        conn.releasing = asyncio.Event()
        task = asyncio.create_task(server.inspect_schema())
        await conn.releasing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert [r["outcome"] for r in _records(_audit_to_tmp)] == ["ok"]


def test_database_error_response_stays_within_byte_cap(monkeypatch, _audit_to_tmp):
    """Postgres quotes the bad value: SELECT repeat('x', 300000)::int fails with a 300 kB message."""
    err = asyncpg.InvalidTextRepresentationError('invalid input syntax for type integer: "' + "x" * 300_000 + '"')
    fakes.install(monkeypatch, server, fakes.Conn(error=err))

    async def via_fastmcp():
        # the text an agent receives, FastMCP's prefix included
        with pytest.raises(ToolError) as info:
            await server.mcp.call_tool("query", {"sql": "SELECT repeat('x', 300000)::int"})
        return str(info.value)

    text = asyncio.run(via_fastmcp())
    assert text.startswith(server.TOOL_ERROR_PREFIX.format("query") + "Error: database error 22P02")
    assert len(text.encode("utf-8")) <= server.MAX_BYTES
    assert "output truncated" in text
    [record] = _records(_audit_to_tmp)
    assert record["outcome"] == "error"
    assert record["output_bytes"] <= server.MAX_BYTES


class _BusyPool:
    """Every pooled connection is taken: acquire waits out its timeout, as asyncpg does."""

    def __init__(self):
        self.acquire_timeouts = []

    def acquire(self, timeout=None):
        self.acquire_timeouts.append(timeout)

        class _Wait:
            async def __aenter__(self):
                raise asyncio.TimeoutError()

            async def __aexit__(self, *exc):
                raise AssertionError("never acquired, so never released")

        return _Wait()


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_pool_timeout_is_a_generic_error_with_an_audit_line(tool, monkeypatch, _audit_to_tmp):
    pool = _BusyPool()

    async def busy_get_pool():
        return pool

    monkeypatch.setattr(server, "get_pool", busy_get_pool)
    with pytest.raises(ToolError) as info:
        asyncio.run(CALLS[tool]())

    assert str(info.value) == server.POOL_BUSY
    assert pool.acquire_timeouts == [server.POOL_ACQUIRE_TIMEOUT_S]
    [record] = _records(_audit_to_tmp)
    assert (record["tool"], record["outcome"]) == (tool, "pool_timeout")
    assert record["output_bytes"] == len(server.POOL_BUSY.encode("utf-8"))
    assert "sqlstate" not in record
    assert "canary-123" not in _audit_to_tmp.read_text()


def test_timeout_inside_the_call_is_not_a_pool_timeout(monkeypatch, _audit_to_tmp):
    """Only the wait for a connection maps to pool_timeout; a TimeoutError after acquiring stays an error."""

    class Late(fakes.Conn):
        def cursor(self, sql, *args, prefetch=None):
            raise asyncio.TimeoutError()

    fakes.install(monkeypatch, server, Late())
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(server.query("SELECT 1"))
    assert [r["outcome"] for r in _records(_audit_to_tmp)] == ["error"]


def test_tools_pass_the_acquire_timeout(monkeypatch, _audit_to_tmp):
    conn = fakes.Conn(rows=[{"one": 1}])
    pool = fakes.Pool(conn)

    async def fake_get_pool():
        return pool

    monkeypatch.setattr(server, "get_pool", fake_get_pool)
    monkeypatch.setattr(server, "POOL_ACQUIRE_TIMEOUT_S", 0.25)
    assert "(1 row)" in asyncio.run(server.query("SELECT 1 AS one"))
    assert pool.acquire_timeouts == [0.25]
