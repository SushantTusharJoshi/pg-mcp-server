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


# -- fixed nesting cap, checked on tokens before the parser runs ----------------------------------------------
# The parser's own limit moves with how much stack the caller already uses, and nested ARRAY[...] takes about
# 2.3 times longer to parse per level (about 5 s at 18 levels, run inside the event loop). A fixed cap on
# bracket depth, counted on tokens, refuses both the same way on every transport, before any parsing.

NESTED_TOO_DEEPLY = "the SQL is nested too deeply to check"


def _parse_must_not_run(monkeypatch):
    from pg_mcp import sql_guard

    def boom(*args, **kwargs):
        raise AssertionError("sqlglot.parse ran on SQL over the nesting cap")

    monkeypatch.setattr(sql_guard.sqlglot, "parse", boom)


def _with_extra_frames(n, fn):
    """Call fn with n more Python frames on the stack than now (a deeper transport, in effect)."""
    def rec(k):
        return fn() if k == 0 else rec(k - 1)
    return rec(n)


def test_cap_values():
    from pg_mcp import sql_guard

    assert sql_guard.MAX_NESTING == 16
    assert sql_guard.MAX_BRACKET_NESTING == 8  # Postgres arrays have at most 6 dimensions


@pytest.mark.parametrize(
    "sql",
    [
        _nested(17).replace("'nested-secret'", "1"),
        "SELECT " + "abs(" * 17 + "1" + ")" * 17,
        "SELECT " + "(SELECT " * 17 + "1" + ")" * 17,
        "SELECT * FROM " + "(SELECT * FROM " * 17 + "books" + ") t" * 17,
        "SELECT " + "ARRAY[" * 9 + "1" + "]" * 9,
        "SELECT " + "ARRAY[(" * 9 + "1" + ")]" * 9,
    ],
)
def test_over_the_cap_is_refused_before_parsing(monkeypatch, sql):
    _parse_must_not_run(monkeypatch)
    assert check_sql(sql) == NESTED_TOO_DEEPLY
    assert redact_sql(sql) is None


def test_refusal_is_the_same_at_any_stack_depth():
    sql = _nested(17)
    assert check_sql(sql) == _with_extra_frames(600, lambda: check_sql(sql)) == NESTED_TOO_DEEPLY


# Each form at exactly the cap; paren-case is the heaviest single form measured (about 40 frames a level).
AT_THE_CAP = [
    "SELECT " + "(" * 16 + "1" + ")" * 16,
    "SELECT " + "abs(" * 16 + "1" + ")" * 16,
    "SELECT " + "(SELECT " * 16 + "1" + ")" * 16,
    "SELECT 1 WHERE " + "EXISTS (SELECT 1 WHERE " * 16 + "true" + ")" * 16,
    "SELECT " + "(CASE WHEN " * 16 + "true" + " THEN 1 END)" * 16,
    "SELECT " + "(NOT " * 16 + "true" + ")" * 16,
    "SELECT " + "ROW(" * 16 + "1" + ")" * 16,
    "SELECT " + "CAST(" * 16 + "1" + " AS int)" * 16,
    "SELECT " + "ARRAY[" * 8 + "1" + "]" * 8,
    "SELECT " + "ARRAY[(" * 8 + "1" + ")]" * 8,
]


@pytest.mark.parametrize("sql", AT_THE_CAP)
def test_at_the_cap_parses_even_with_a_deeper_stack(sql):
    """Measured transports call check_sql about 26 to 29 frames deep; 200 extra frames leave a wide margin."""
    assert check_sql(sql) is None
    assert _with_extra_frames(200, lambda: check_sql(sql)) is None
    assert _with_extra_frames(200, lambda: redact_sql(sql)) is not None


def test_brackets_in_literals_and_comments_do_not_count():
    sql = "SELECT '" + "(" * 40 + "', $$" + "[" * 40 + "$$ /* " + "(" * 40 + " */ FROM books -- " + "(" * 40
    assert check_sql(sql) is None



# -- the RecursionError backstop: deep nesting without brackets still reaches the parser -----------------------
DEEP_WITHOUT_BRACKETS = [
    "SELECT " + "CASE WHEN true THEN " * 1000 + "1" + " END" * 1000,
    "SELECT " + "NOT " * 1000 + "true",
]


@pytest.mark.parametrize("sql", DEEP_WITHOUT_BRACKETS)
def test_backstop_refuses_deep_nesting_without_brackets(monkeypatch, _audit_to_tmp, sql):
    from pg_mcp import sql_guard

    assert not sql_guard._too_deep(sql)  # the cap does not see it, so the parser's RecursionError must
    assert check_sql(sql) == NESTED_TOO_DEEPLY
    assert redact_sql(sql) is None
    db = fakes.install(monkeypatch, server, fakes.Conn(rows=[{"n": 1}]))
    assert asyncio.run(server.query(sql)) == "Error: query refused: the SQL is nested too deeply to check."
    assert db.calls == []
    (rec,) = _records(_audit_to_tmp)
    assert rec["outcome"] == "refused" and rec["sql"] is None and rec["sql_unparsed"] is True
    assert rec["sql_sha256"] == hashlib.sha256(sql.encode("utf-8")).hexdigest()


def test_braces_count_toward_the_cap(monkeypatch):
    _parse_must_not_run(monkeypatch)
    assert check_sql("SELECT " + "{" * 17 + "1" + "}" * 17) == NESTED_TOO_DEEPLY
