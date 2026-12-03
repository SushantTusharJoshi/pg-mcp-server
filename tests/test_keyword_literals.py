"""The keyword blocklist skips string literals that are certainly data, and nothing else.

A read such as WHERE title ILIKE '%update%' used to be refused as DDL/DML. Every case the tool
refused before and that is not one plain read must still be refused before the database.
"""

import asyncio

import pytest

from pg_mcp import server
from pg_mcp.sql_guard import blank_string_literals
from tests import fakes
from tests.keyword_literal_cases import ALLOWED, STILL_REFUSED
from tests.sql_corpus import REFUSED


@pytest.fixture
def db(monkeypatch):
    return fakes.install(monkeypatch, server, fakes.Conn(rows=[{"w": "x"}]))


@pytest.fixture
def no_db(monkeypatch):
    async def refuse_pool():
        raise AssertionError("reached the database")

    monkeypatch.setattr(server, "get_pool", refuse_pool)


def _keyword_hit(sql):
    return server.BLOCKED_KEYWORDS.search(sql) is not None


@pytest.mark.parametrize("name", sorted(ALLOWED))
def test_keyword_inside_a_literal_is_not_refused(name, db):
    sql = ALLOWED[name]
    assert _keyword_hit(sql), "case must contain a blocked keyword"
    out = asyncio.run(server.query(sql))
    assert not out.startswith("Error:"), out
    assert db.calls == [(sql, ())]  # the agent's SQL reached the database unchanged


@pytest.mark.parametrize("name", sorted(STILL_REFUSED))
def test_keyword_outside_a_certain_literal_is_refused(name, no_db):
    out = asyncio.run(server.query(STILL_REFUSED[name]))
    assert out.startswith("Error:"), out


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_every_corpus_case_is_still_refused(name, no_db):
    out = asyncio.run(server.query(REFUSED[name]))
    assert out.startswith("Error:"), out


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_corpus_keywords_stay_visible_to_the_blocklist(name):
    """Blanking never hides a keyword the blocklist saw in a corpus case."""
    sql = REFUSED[name]
    assert _keyword_hit(blank_string_literals(sql)) == _keyword_hit(sql)


def test_blanking_keeps_length_and_everything_outside_literals():
    sql = "SELECT title /* note */ FROM books WHERE title ILIKE '%update%' AND isbn = $$x$$"
    out = blank_string_literals(sql)
    assert len(out) == len(sql)
    assert out == "SELECT title /* note */ FROM books WHERE title ILIKE " + " " * 10 + " AND isbn = " + " " * 5


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'update'; SELECT 'delete'",  # more than one statement
        "SELECT 'update' FROM",  # does not parse
        "SELECT 'unterminated update",  # does not tokenize
        "SELECT 'x\\y', 'update'",  # a backslash anywhere
    ],
)
def test_nothing_is_blanked_when_in_doubt(sql):
    assert blank_string_literals(sql) == sql


def test_refusal_message_is_unchanged(no_db):
    out = asyncio.run(server.query("SELECT 1 -- update"))
    assert out == "Error: only SELECT queries are allowed. DDL/DML statements are blocked."


@pytest.mark.parametrize(
    "call",
    [
        "query_to_xml('q', true, true, '')",
        "query_to_xmlschema('q', true, true, '')",
        "query_to_xml_and_xmlschema('q', true, true, '')",
        "ts_stat('q')",
        "pg_catalog.ts_stat('q')",
        "ts_rewrite('a'::tsquery, 'q')",
        "crosstab('q')",
        "dblink('c', 'q')",
        "dblink_exec('c', 'q')",
    ],
)
def test_functions_that_run_sql_text_keep_their_literals_scanned(call):
    """These run their text argument as SQL. sqlglot does not model them (exp.Anonymous), so their
    literals are never blanked; if a sqlglot upgrade starts modelling one, this fails first."""
    sql = f"SELECT {call}"
    assert blank_string_literals(sql) == sql


def test_sql_too_deep_for_the_parser_is_scanned_as_it_is():
    """sqlglot raises RecursionError on deep nesting; the blocklist then scans the raw text, as before."""
    sql = "SELECT " + "(" * 3000 + "'x'" + ")" * 3000 + " AS c -- delete"
    assert blank_string_literals(sql) == sql
    assert _keyword_hit(blank_string_literals(sql))


def test_sqlglot_is_the_reviewed_version():
    """The blanking relies on sqlglot's tokenizer reading string boundaries as Postgres does. A new
    sqlglot release must be reviewed (and the attack cases rerun) before the pin and this constant move."""
    import importlib.metadata
    import pathlib

    from pg_mcp.sql_guard import SQLGLOT_REVIEWED_VERSION

    assert importlib.metadata.version("sqlglot") == SQLGLOT_REVIEWED_VERSION
    pyproject = (pathlib.Path(__file__).parent.parent / "pyproject.toml").read_text()
    assert f'"sqlglot=={SQLGLOT_REVIEWED_VERSION}"' in pyproject


@pytest.mark.parametrize("name", ["ts_stat", "ts_rewrite", "crosstab"])
def test_sql_text_functions_are_denied_by_the_parser(name):
    from pg_mcp.sql_guard import check_sql

    assert check_sql(f"SELECT * FROM {name}(x) t") == f"function {name}() is not allowed"


def test_review_payload_is_not_blanked():
    from tests.keyword_literal_cases import UNICODE_GLUE_CODE_POINTS

    for cp in UNICODE_GLUE_CODE_POINTS:
        sql = STILL_REFUSED[f"unicode_glue_{ord(cp):04x}"]
        assert blank_string_literals(sql) == sql
        assert _keyword_hit(blank_string_literals(sql))
