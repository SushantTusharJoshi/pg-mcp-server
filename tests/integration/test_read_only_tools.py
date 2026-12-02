"""inspect_schema and search_books run read-only under the statement timeout, like query.

Their SQL is written by the server, so the agent cannot make it slow or make
it write. These tests swap the statement at the driver (asyncpg's
Connection.fetch) for a slow one or a write, which is what a future change to
that SQL, or an expensive catalog on a big database, would look like. The
transaction and timeout the tool set up are the real ones.
"""

from __future__ import annotations

import contextlib
import time

import asyncpg
import pytest

from pg_mcp import server
from tests.integration.conftest import run

pytestmark = pytest.mark.integration

TOOLS = {
    "inspect_schema (tables)": (server.inspect_schema, ()),
    "inspect_schema (one table)": (server.inspect_schema, ("books",)),
    "search_books": (server.search_books, ("Kindred",)),
}

SLOW = "SELECT pg_sleep(30)"
# mcp_readonly has no INSERT right either, but READ ONLY is checked first:
# 25006 here proves the transaction mode, 42501 would mean it was missing.
WRITE = "INSERT INTO genres (name) VALUES ('read-only-probe')"


@contextlib.contextmanager
def swapped(statement: str):
    """Run `statement` (without parameters) wherever a tool calls conn.fetch, inside the block only
    (the admin connection behind db_state uses fetch too)."""
    real = asyncpg.connection.Connection.fetch

    async def fetch(self, query, *args, **kwargs):
        return await real(self, statement, **kwargs)

    asyncpg.connection.Connection.fetch = fetch
    try:
        yield
    finally:
        asyncpg.connection.Connection.fetch = real


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_slow_statement_is_cancelled_by_statement_timeout(name, monkeypatch, _audit_to_tmp):
    tool, args = TOOLS[name]
    monkeypatch.setattr(server, "STATEMENT_TIMEOUT_MS", 500)
    started = time.monotonic()
    with swapped(SLOW), pytest.raises(server.QueryError) as info:
        run(tool, *args)
    assert info.value.sqlstate == "57014"  # query_canceled
    assert time.monotonic() - started < 10
    assert '"outcome":"error"' in _audit_to_tmp.read_text()


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_write_is_refused_by_the_read_only_transaction(name, db_state):
    tool, args = TOOLS[name]
    before = db_state()
    with swapped(WRITE), pytest.raises(server.QueryError) as info:
        run(tool, *args)
    assert info.value.sqlstate == "25006"  # read_only_sql_transaction
    assert db_state() == before


def test_tools_still_answer_inside_the_transaction():
    assert "books" in run(server.inspect_schema)
    assert "PRIMARY KEY" in run(server.inspect_schema, "books")
    assert "Kindred" in run(server.search_books, "Kindred")
