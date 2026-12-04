"""The keyword blocklist matches the raw SQL, string literals included (as on main).

Night 2 item 3 tried to skip literals with sqlglot and was dropped for safety: its tokenizer reads
some SQL differently from Postgres (non-ASCII characters next to $a$, `#--`, `/*` after root
operators), and each difference hid a real DELETE from both Python layers. These tests pin main's
behaviour: every review payload and every keyword inside a literal is refused before the database.
"""

import asyncio

import pytest

from pg_mcp import server
from pg_mcp.sql_guard import check_sql
from tests.keyword_literal_cases import REFUSED_BY_DESIGN, STILL_REFUSED, UNICODE_GLUE_CODE_POINTS
from tests.sql_corpus import REFUSED


@pytest.fixture
def no_db(monkeypatch):
    async def refuse_pool():
        raise AssertionError("reached the database")

    monkeypatch.setattr(server, "get_pool", refuse_pool)


BLOCKED = "Error: only SELECT queries are allowed. DDL/DML statements are blocked."


@pytest.mark.parametrize("name", sorted(REFUSED_BY_DESIGN))
def test_keyword_inside_a_literal_is_refused_by_design(name, no_db):
    """Fails closed: the blocklist does not try to tell a literal from code."""
    assert asyncio.run(server.query(REFUSED_BY_DESIGN[name])) == BLOCKED


@pytest.mark.parametrize("name", sorted(STILL_REFUSED))
def test_review_payloads_and_writes_are_refused(name, no_db):
    out = asyncio.run(server.query(STILL_REFUSED[name]))
    assert out.startswith("Error:"), out


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_every_corpus_case_is_still_refused(name, no_db):
    out = asyncio.run(server.query(REFUSED[name]))
    assert out.startswith("Error:"), out


def test_review_payloads_are_stopped_by_the_raw_blocklist():
    """The payloads that slipped past a parser-based exception all hold DELETE in the raw text."""
    names = ["hash_minus_comment", "square_root_comment", "cube_root_comment", "cte_into_ts_stat"]
    names += [f"unicode_glue_{ord(cp):04x}" for cp in UNICODE_GLUE_CODE_POINTS]
    for name in names:
        assert server.BLOCKED_KEYWORDS.search(STILL_REFUSED[name]), name


def test_the_same_search_works_with_a_bound_parameter(monkeypatch):
    from tests import fakes

    db = fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Night 2 update notes"}]))
    out = asyncio.run(server.query("SELECT title FROM books WHERE title ILIKE $1", ["%update%"]))
    assert "Night 2 update notes" in out
    assert db.calls == [("SELECT title FROM books WHERE title ILIKE $1", ("%update%",))]


@pytest.mark.parametrize("name", ["ts_stat", "ts_rewrite", "crosstab", "crosstab2", "crosstab3", "crosstab4",
                                  "connectby"])
def test_sql_text_functions_are_denied_by_the_parser(name):
    """They run a text argument as SQL, and the text can be built where no check sees it."""
    assert check_sql(f"SELECT * FROM {name}(x) t") == f"function {name}() is not allowed"
    assert check_sql(f"SELECT * FROM pg_catalog.{name}(x) t") == f"function {name}() is not allowed"


TABLEFUNC_SQL_TEXT = ["crosstab2", "crosstab3", "crosstab4", "connectby"]
NAME_FORMS = {
    "bare": "{n}",
    "upper": "{N}",
    "quoted": '"{n}"',
    "public": "public.{n}",
    "public_quoted_name": 'public."{n}"',
    "both_quoted": '"public"."{n}"',
    "pg_catalog_quoted": '"pg_catalog"."{n}"',
    "three_part": "bookstore.public.{n}",
}


@pytest.mark.parametrize("form", sorted(NAME_FORMS))
@pytest.mark.parametrize("name", TABLEFUNC_SQL_TEXT)
def test_tablefunc_sql_text_functions_are_denied_in_every_spelling(name, form):
    """tablefunc installs into any schema (public by default), so the parser matches the name whatever the
    schema or quoting; the text argument is built without a blocked keyword, so only the parser stops it."""
    fn = NAME_FORMS[form].format(n=name, N=name.upper())
    sql = f"SELECT * FROM {fn}(concat('DEL', 'ETE FROM books RETURNING 1')) t"
    assert not server.BLOCKED_KEYWORDS.search(sql)
    assert check_sql(sql) == f"function {name}() is not allowed"
    assert check_sql(f"SELECT {fn}('a', 1)") == f"function {name}() is not allowed"


@pytest.mark.parametrize("name", TABLEFUNC_SQL_TEXT)
def test_tablefunc_sql_text_functions_are_refused_by_the_query_tool(name, no_db):
    sql = f"SELECT * FROM public.\"{name}\"(concat('DEL', 'ETE FROM books RETURNING 1')) t"
    assert asyncio.run(server.query(sql)) == f"Error: query refused: function {name}() is not allowed."


def test_sqlglot_is_the_reviewed_version():
    """The parser checks and the audit redaction were reviewed against this sqlglot; moving the pin is a
    reviewed change (rerun the corpus and these cases)."""
    import importlib.metadata
    import pathlib

    from pg_mcp.sql_guard import SQLGLOT_REVIEWED_VERSION

    assert importlib.metadata.version("sqlglot") == SQLGLOT_REVIEWED_VERSION
    pyproject = (pathlib.Path(__file__).parent.parent / "pyproject.toml").read_text()
    assert f'"sqlglot=={SQLGLOT_REVIEWED_VERSION}"' in pyproject
