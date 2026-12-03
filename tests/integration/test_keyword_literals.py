"""Keywords inside string literals, against a real Postgres (bookstore suite).

ALLOWED cases run through the query tool and Postgres runs each as one plain read (inside the
READ ONLY transaction, as a prepared statement, so it cannot be more than one statement);
STILL_REFUSED cases are refused before the database. State is compared before and after.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from pg_mcp import server
from tests.integration.conftest import admin, run
from tests.keyword_literal_cases import ALLOWED, STILL_REFUSED

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("name", sorted(ALLOWED))
def test_literal_keyword_read_runs_on_postgres(name, db_state, _audit_to_tmp):
    before = db_state()
    out = run(server.query, ALLOWED[name])
    assert not out.startswith("Error"), out
    assert db_state() == before
    (rec,) = [json.loads(x) for x in _audit_to_tmp.read_text().splitlines()]
    assert rec["outcome"] == "ok"


def test_title_search_for_a_keyword_finds_the_row(db_state):
    """The acceptance case: a title holding a blocked word is found by ILIKE in the SQL text."""
    admin("INSERT INTO books (title, author_id, genre_id, published_year, isbn) "
          "VALUES ('Night 2 update notes', 1, 1, 2026, '000-NIGHT2-LIT')")
    try:
        out = run(server.query, "SELECT title FROM books WHERE title ILIKE '%update%'")
        assert "Night 2 update notes" in out
        assert "(1 row)" in out
    finally:
        admin("DELETE FROM books WHERE isbn = '000-NIGHT2-LIT'")


@pytest.mark.parametrize("name", sorted(STILL_REFUSED))
def test_still_refused_before_postgres(name, db_state, monkeypatch):
    async def no_db():
        raise AssertionError(f"{name} reached the database")

    before = db_state()
    monkeypatch.setattr(server, "get_pool", no_db)
    out = asyncio.run(server.query(STILL_REFUSED[name]))
    assert out.startswith("Error:"), out
    assert db_state() == before


def test_review_payload_is_several_statements_to_postgres():
    """Postgres itself reads the review payload as more than one statement (the DELETE is code, not a
    string), checked by preparing it, which never runs it; the tool refuses it before the database."""
    import asyncpg

    from tests.integration.conftest import _readonly_conn
    from tests.keyword_literal_cases import UNICODE_GLUE_CODE_POINTS

    async def prepare(sql):
        conn = await _readonly_conn()
        try:
            await conn.prepare(sql)
        finally:
            await conn.close()

    payload = STILL_REFUSED[f"unicode_glue_{ord(UNICODE_GLUE_CODE_POINTS[0]):04x}"]
    with pytest.raises(asyncpg.PostgresSyntaxError, match="multiple commands"):
        asyncio.run(prepare(payload))
