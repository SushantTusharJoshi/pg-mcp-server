"""SEC L9a: SQL nested too deeply for the parser is refused and audited, not lost.

sqlglot parses recursively, so a query with a few thousand nested parentheses raised
RecursionError in check_sql and redact_sql. Neither caught it and both run before the
call's try block, so the agent got "Error executing tool query" and the audit log got
no record for the call.
"""

import asyncio
import hashlib
import json

import pytest
from mcp import Client

from pg_mcp import server
from pg_mcp.sql_guard import check_sql, redact_sql
from tests import fakes

# the acceptance sweep's reproduction used 3000; 60 is already past what the parser can handle
DEPTHS = [60, 3000]


def _nested(depth: int) -> str:
    return "SELECT " + "(" * depth + "'nested-secret'" + ")" * depth


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("depth", DEPTHS)
def test_check_sql_refuses_instead_of_raising(depth):
    assert check_sql(_nested(depth)) == "the SQL is nested too deeply to check"


@pytest.mark.parametrize("depth", DEPTHS)
def test_redact_sql_gives_up_instead_of_raising(depth):
    assert redact_sql(_nested(depth)) is None


def test_shallow_nesting_still_parses():
    sql = _nested(10)
    assert check_sql(sql) is None
    assert redact_sql(sql) == "SELECT " + "(" * 10 + "?" + ")" * 10


@pytest.mark.parametrize("depth", DEPTHS)
def test_query_refuses_and_writes_one_record_with_only_the_hash(monkeypatch, _audit_to_tmp, depth):
    db = fakes.install(monkeypatch, server, fakes.Conn(rows=[{"n": 1}]))
    sql = _nested(depth)
    out = asyncio.run(server.query(sql))
    assert out == "Error: query refused: the SQL is nested too deeply to check."
    assert db.calls == []  # refused before the database

    (rec,) = _records(_audit_to_tmp)
    assert rec["tool"] == "query"
    assert rec["outcome"] == "refused"
    assert rec["sql"] is None
    assert rec["sql_unparsed"] is True
    assert rec["sql_sha256"] == hashlib.sha256(sql.encode("utf-8")).hexdigest()
    assert "nested-secret" not in _audit_to_tmp.read_text()


def test_mcp_client_gets_a_refusal_and_the_next_call_is_audited_too(monkeypatch, _audit_to_tmp):
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"n": 1}]))

    async def go():
        async with Client(server.mcp) as client:
            deep = await client.call_tool("query", {"sql": _nested(3000)})
            plain = await client.call_tool("query", {"sql": "SELECT 1"})
            return deep, plain

    deep, plain = asyncio.run(go())
    assert deep.is_error is True
    assert deep.content[0].text == "Error: query refused: the SQL is nested too deeply to check."
    assert plain.is_error is False
    assert [r["outcome"] for r in _records(_audit_to_tmp)] == ["refused", "ok"]
