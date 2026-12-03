"""Refusals reach an MCP client as error results (isError: true), like database errors.

They used to come back as ordinary results (isError: false) whose text started with "Error:",
so an agent branching on isError took a refused write for a success.
"""

import asyncio
import json

import asyncpg
import pytest
from mcp import types
from starlette.testclient import TestClient

from pg_mcp import auth, http_app, server
from tests import fakes


def _call(name, arguments):
    """One tools/call through the MCP request handler (the path stdio and HTTP both use)."""
    handler = server.mcp._mcp_server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name,
                                                                                            arguments=arguments))
    return asyncio.run(handler(request)).root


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
    assert result.isError is True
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
    assert result.isError is True
    assert result.content[0].text == server.AUDIT_FAILED


def test_database_error_is_an_error_result_too(monkeypatch):
    err = asyncpg.exceptions.InvalidTextRepresentationError("invalid input syntax for type integer")
    fakes.install(monkeypatch, server, fakes.Conn(error=err))
    result = _call("query", {"sql": "SELECT 'x'::int"})
    assert result.isError is True
    assert "Error: database error" in result.content[0].text


def test_a_successful_call_is_not_an_error(db):
    result = _call("query", {"sql": "SELECT title FROM books"})
    assert result.isError is False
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
    assert result.isError is True
    assert result.content[0].text == server.AUDIT_FAILED
    assert "Kindred" not in result.content[0].text
