"""Every tool runs its SQL inside a READ ONLY transaction with the statement timeout.

Before, only query did; inspect_schema and search_books sent their SQL with
no transaction and no timeout. The real-Postgres side (a slow statement times
out, a write is refused) is in tests/integration/test_read_only_tools.py.
"""

import asyncio

import pytest

from pg_mcp import server
from tests import fakes

COLUMNS = [{"column_name": "id", "data_type": "integer", "is_nullable": "NO", "column_default": None}]

CALLS = {
    "inspect_schema (tables)": lambda: server.inspect_schema(),
    "inspect_schema (one table)": lambda: server.inspect_schema("books"),
    "query": lambda: server.query("SELECT 1"),
    "search_books": lambda: server.search_books("Kindred", min_rating=4.0, in_stock=True),
}


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setattr(server, "STATEMENT_TIMEOUT_MS", 1234)
    return fakes.install(monkeypatch, server, fakes.Conn(
        rows=[{"n": 1}],
        fetch_rows={
            "information_schema.tables": [{"table_name": "books", "row_count": 20}],
            "information_schema.columns": COLUMNS,
            "FROM books b": [fakes.BOOK],
        },
    ))


@pytest.mark.parametrize("name", sorted(CALLS))
def test_every_statement_runs_read_only_after_the_timeout(conn, name):
    out = asyncio.run(CALLS[name]())
    assert not out.startswith("Error:"), out
    events = conn.events
    assert events[:2] == ["BEGIN READ ONLY", "SET LOCAL statement_timeout = 1234"]
    assert events[-1] == "END"
    statements = events[2:-1]
    assert statements and set(statements) == {"STATEMENT"}  # nothing ran outside the transaction


@pytest.mark.parametrize("name", sorted(CALLS))
def test_every_tool_uses_the_same_timeout_setting(conn, monkeypatch, name):
    monkeypatch.setattr(server, "STATEMENT_TIMEOUT_MS", 777)
    asyncio.run(CALLS[name]())
    assert "SET LOCAL statement_timeout = 777" in conn.events
