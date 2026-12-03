"""Keyword blocklist regression cases against a real Postgres (bookstore suite).

Every case is refused before the database, state unchanged. A title holding a blocked word is still
found by binding the pattern as a parameter. Postgres itself reads the review payloads as several
statements, so the DELETE in them is code, not a string.
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from pg_mcp import server
from tests.integration.conftest import _readonly_conn, admin, run
from tests.keyword_literal_cases import REFUSED_BY_DESIGN, STILL_REFUSED, UNICODE_GLUE_CODE_POINTS

pytestmark = pytest.mark.integration

CASES = {**{f"by_design_{k}": v for k, v in REFUSED_BY_DESIGN.items()}, **STILL_REFUSED}


@pytest.mark.parametrize("name", sorted(CASES))
def test_refused_before_postgres(name, db_state, monkeypatch):
    async def no_db():
        raise AssertionError(f"{name} reached the database")

    before = db_state()
    monkeypatch.setattr(server, "get_pool", no_db)
    out = asyncio.run(server.query(CASES[name]))
    assert out.startswith("Error:"), out
    assert db_state() == before


def test_title_search_for_a_keyword_works_with_a_parameter():
    admin("INSERT INTO books (title, author_id, genre_id, published_year, isbn) "
          "VALUES ('Night 2 update notes', 1, 1, 2026, '000-NIGHT2-LIT')")
    try:
        out = run(server.query, "SELECT title FROM books WHERE title ILIKE $1", ["%update%"])
        assert "Night 2 update notes" in out
        assert "(1 row)" in out
        assert run(server.query, "SELECT title FROM books WHERE title ILIKE '%update%'").startswith("Error:")
    finally:
        admin("DELETE FROM books WHERE isbn = '000-NIGHT2-LIT'")


@pytest.mark.parametrize(
    "name",
    ["hash_minus_comment", "square_root_comment", "cube_root_comment",
     f"unicode_glue_{ord(UNICODE_GLUE_CODE_POINTS[0]):04x}"],
)
def test_review_payload_is_several_statements_to_postgres(name):
    """Prepared as mcp_readonly (never executed): Postgres reports more than one command."""

    async def prepare(sql):
        conn = await _readonly_conn()
        try:
            await conn.prepare(sql)
        finally:
            await conn.close()

    with pytest.raises(asyncpg.PostgresSyntaxError, match="multiple commands"):
        asyncio.run(prepare(STILL_REFUSED[name]))
