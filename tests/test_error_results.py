"""Refusals reach an MCP client as error results (isError: true), like database errors.

They used to come back as ordinary results (isError: false) whose text started with "Error:",
so an agent branching on isError took a refused write for a success.
"""

import asyncio
import json
import logging

import asyncpg
import pytest
from mcp import Client
from starlette.testclient import TestClient

from pg_mcp import auth, http_app, server
from tests import fakes


def _call(name, arguments):
    """One tools/call through an in-process MCP client and the server's request handling (the path stdio and
    HTTP both use)."""

    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(go())


@pytest.fixture
def db(monkeypatch):
    return fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))


@pytest.mark.parametrize(
    ("sql", "start"),
    [
        ("DELETE FROM books", "Error: only SELECT queries are allowed"),  # keyword blocklist
        ("SELECT 1; SELECT 2", "Error: query refused: expected exactly one statement"),  # parser
        ("SELECT * INTO newtab FROM books", "Error: query refused: INTO is not allowed"),
        ("SELECT pg_notify('c', 'x')", "Error: query refused: function pg_notify() is not allowed"),
    ],
)
def test_refusal_is_an_error_result(db, sql, start):
    result = _call("query", {"sql": sql})
    assert result.is_error is True
    (content,) = result.content
    assert content.text.startswith(start), content.text  # the text itself is unchanged
    assert db.calls == []  # still refused before the database


def test_refusal_is_still_audited_as_refused(db, _audit_to_tmp):
    _call("query", {"sql": "DROP TABLE books"})
    (rec,) = [json.loads(x) for x in _audit_to_tmp.read_text().splitlines()]
    assert rec["outcome"] == "refused"


def test_withheld_refusal_is_an_error_result(db, monkeypatch, tmp_path):
    monkeypatch.setenv("PG_MCP_AUDIT_LOG", str(tmp_path / "missing-dir" / "audit.jsonl"))
    result = _call("query", {"sql": "DROP TABLE books"})
    assert result.is_error is True
    assert result.content[0].text == server.AUDIT_FAILED


def test_database_error_is_an_error_result_too(monkeypatch):
    err = asyncpg.exceptions.InvalidTextRepresentationError("invalid input syntax for type integer")
    fakes.install(monkeypatch, server, fakes.Conn(error=err))
    result = _call("query", {"sql": "SELECT 'x'::int"})
    assert result.is_error is True
    assert "Error: database error" in result.content[0].text


def test_a_successful_call_is_not_an_error(db):
    result = _call("query", {"sql": "SELECT title FROM books"})
    assert result.is_error is False
    assert "Kindred" in result.content[0].text


def test_direct_python_callers_still_get_the_text(db):
    out = asyncio.run(server.query("DELETE FROM books"))
    assert isinstance(out, str)
    assert out.startswith("Error: only SELECT queries are allowed")


def test_refusal_over_http_is_an_error_result(db):
    token = "t-" + "x" * 40
    tokens = json.dumps({"a": {"sha256": auth.hash_token(token), "tools": ["query"]}})
    app = http_app.build_app(server.mcp, tokens)
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "Authorization": f"Bearer {token}"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "query", "arguments": {"sql": "UPDATE books SET price = 0"}}}
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        r = c.post("/mcp", content=json.dumps(body), headers=headers)
    assert r.status_code == 200
    result = r.json()["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith("Error: only SELECT queries are allowed")


def test_withheld_successful_result_is_an_error_result(db, monkeypatch, tmp_path):
    """A read whose audit record cannot be written is withheld; over MCP that is an error, not a success."""
    monkeypatch.setenv("PG_MCP_AUDIT_LOG", str(tmp_path / "missing-dir" / "audit.jsonl"))
    result = _call("query", {"sql": "SELECT title FROM books"})
    assert result.is_error is True
    assert result.content[0].text == server.AUDIT_FAILED
    assert "Kindred" not in result.content[0].text


@pytest.mark.parametrize(
    "err",
    [
        # a server error quoting a row value
        asyncpg.exceptions.InvalidTextRepresentationError('invalid input syntax for type integer: "secret-in-row"'),
        # a client-side error quoting a parameter value (not a PostgresError, so it reaches the SDK as a crash)
        asyncpg.exceptions._base.DataError("invalid input for query argument $1: 'secret-in-row' (expected int)"),
    ],
)
def test_failed_call_leaves_no_values_in_the_log(monkeypatch, caplog, err):
    """The SDK logs a failed call's text and a crash's traceback; values in them must not reach the log."""
    fakes.install(monkeypatch, server, fakes.Conn(error=err))
    caplog.set_level(logging.INFO)
    result = _call("query", {"sql": "SELECT $1::int", "params": ["x"]})
    assert result.is_error is True
    assert "secret-in-row" not in caplog.text
    assert all("secret-in-row" not in str(r.exc_info) for r in caplog.records)


def test_client_side_error_case_is_not_a_postgres_error():
    """The second case above must take the SDK's crash path (traceback logged at ERROR), not the ToolError one."""
    assert not issubclass(asyncpg.exceptions._base.DataError, asyncpg.PostgresError)
