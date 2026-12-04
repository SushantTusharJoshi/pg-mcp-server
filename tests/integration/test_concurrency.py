"""Concurrency regressions against a real Postgres (docs/load/concurrency-2026-11-28.md).

The full ramp is scripts/load/harness.py, run by hand; these pin the three defects it found.
"""

from __future__ import annotations

import asyncio
import json

import asyncpg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pg_mcp import server
from tests.integration.conftest import _admin

pytestmark = pytest.mark.integration

BACKENDS_SQL = "SELECT count(*) FROM pg_stat_activity WHERE usename = $1"


def test_cold_start_burst_stays_within_the_pool(db_state):
    """50 agents calling at once on a cold server: one pool, at most POOL_MAX_SIZE connections."""
    before = db_state()

    async def go():
        server._pool = None
        created = []
        create_pool = asyncpg.create_pool

        def spy(*args, **kwargs):
            created.append(kwargs)
            return create_pool(*args, **kwargs)

        server.asyncpg.create_pool = spy
        try:
            outs = await asyncio.gather(*[server.query("SELECT pg_sleep(0.05), 1 AS one") for _ in range(50)])
            backends = (await _admin(BACKENDS_SQL, server.PG_CONFIG["user"]))[0][0]
        finally:
            server.asyncpg.create_pool = create_pool
            await server.close_pool()
        return outs, created, backends

    outs, created, backends = asyncio.run(go())
    assert all("(1 row)" in out for out in outs)
    assert len(created) == 1
    assert backends <= server.POOL_MAX_SIZE
    assert db_state() == before


def test_cancelled_query_is_audited_and_stopped(_audit_to_tmp):
    """An agent that gives up mid-query: one 'cancelled' record, and Postgres stops the statement."""

    async def go():
        server._pool = None
        try:
            task = asyncio.create_task(server.query("SELECT pg_sleep(3), 'canary-cancel' AS c"))
            await asyncio.sleep(0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # the statement must stop well before pg_sleep(3) would end on its own
            for _ in range(30):
                active = (await _admin(
                    "SELECT count(*) FROM pg_stat_activity WHERE usename = $1 AND state = 'active'",
                    server.PG_CONFIG["user"],
                ))[0][0]
                if active == 0:
                    break
                await asyncio.sleep(0.05)
            return active
        finally:
            await server.close_pool()

    assert asyncio.run(go()) == 0
    records = [json.loads(line) for line in _audit_to_tmp.read_text().splitlines()]
    assert [r["outcome"] for r in records] == ["cancelled"]
    assert "canary-cancel" not in _audit_to_tmp.read_text()


def test_wide_database_error_stays_within_byte_cap(_audit_to_tmp):
    """Postgres quotes the 300 kB bad value in its message; the agent still gets at most QUERY_MAX_BYTES."""

    async def go():
        server._pool = None
        try:
            with pytest.raises(ToolError) as info:
                await server.mcp.call_tool("query", {"sql": "SELECT repeat('x', 300000)::int"})
            return str(info.value)
        finally:
            await server.close_pool()

    text = asyncio.run(go())
    assert "database error 22P02" in text
    assert len(text.encode("utf-8")) <= server.MAX_BYTES


def test_pool_timeout_fails_cleanly_and_is_audited(monkeypatch, _audit_to_tmp):
    """One pooled connection held by a slow query: the next call gets the generic busy error, not a queue."""
    monkeypatch.setattr(server, "POOL_MIN_SIZE", 1)
    monkeypatch.setattr(server, "POOL_MAX_SIZE", 1)
    monkeypatch.setattr(server, "POOL_ACQUIRE_TIMEOUT_S", 0.3)

    async def go():
        server._pool = None
        try:
            holder = asyncio.create_task(server.query("SELECT pg_sleep(1.5), 1 AS held"))
            await asyncio.sleep(0.3)  # the holder has the only connection
            with pytest.raises(ToolError) as info:
                await server.mcp.call_tool("query", {"sql": "SELECT 'canary-busy' AS c"})
            return str(info.value), await holder
        finally:
            await server.close_pool()

    text, held = asyncio.run(go())
    assert text == server.TOOL_ERROR_PREFIX.format("query") + server.POOL_BUSY
    assert "(1 row)" in held
    records = [json.loads(line) for line in _audit_to_tmp.read_text().splitlines()]
    assert [r["outcome"] for r in records] == ["pool_timeout", "ok"]
    assert records[0]["caller"] == "stdio"
    assert 300 <= records[0]["duration_ms"] < 1500
    assert "canary-busy" not in _audit_to_tmp.read_text()
