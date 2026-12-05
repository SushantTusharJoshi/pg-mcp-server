"""PG-F7 and PG-N10: the optional HTTP transport and its static bearer tokens."""

import json
import logging
import secrets

import pytest
from starlette.testclient import TestClient

from pg_mcp import auth, http_app, server
from tests import fakes

FULL = "full-" + secrets.token_urlsafe(24)
SCHEMA_ONLY = "schema-" + secrets.token_urlsafe(24)
TOKENS = json.dumps(
    {
        "analyst": {"sha256": auth.hash_token(FULL), "tools": ["query", "inspect_schema", "search_books"]},
        "catalog-bot": {"sha256": auth.hash_token(SCHEMA_ONLY), "tools": ["inspect_schema"]},
    }
)
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _call(tool, arguments, msg_id=1):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


@pytest.fixture
def client(monkeypatch):
    fakes.install(monkeypatch, server, fakes.Conn(
        rows=[{"title": "Kindred"}],
        fetch_rows={"information_schema.tables": [{"table_name": "books", "row_count": 20}]},
    ))
    app = http_app.build_app(server.mcp, TOKENS)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def _post(client, body, token=None, raw=None):
    headers = dict(HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    content = raw if raw is not None else json.dumps(body)
    return client.post("/mcp", content=content, headers=headers)


def test_missing_token_is_401(client):
    r = _post(client, _call("query", {"sql": "SELECT 1"}))
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


@pytest.mark.parametrize("value", ["Bearer wrong", "Basic " + FULL, FULL, "Bearer ", "bearer " + FULL[:-1]])
def test_wrong_token_is_401(client, value):
    headers = dict(HEADERS, Authorization=value)
    r = client.post("/mcp", content=json.dumps(_call("query", {"sql": "SELECT 1"})), headers=headers)
    assert r.status_code == 401


def test_get_without_token_is_401(client):
    assert client.get("/mcp", headers=HEADERS).status_code == 401


def test_allowed_tool_runs_and_audit_names_the_token(client, _audit_to_tmp):
    r = _post(client, _call("query", {"sql": "SELECT title FROM books WHERE isbn = 'x-123'"}), token=FULL)
    assert r.status_code == 200
    result = r.json()["result"]
    assert result["isError"] is False
    assert "Kindred" in result["content"][0]["text"]
    rec = json.loads(_audit_to_tmp.read_text().splitlines()[-1])
    assert rec["caller"] == "analyst"
    assert rec["tool"] == "query"


def test_scheme_is_case_insensitive(client):
    headers = dict(HEADERS, Authorization=f"bearer {FULL}")
    r = client.post("/mcp", content=json.dumps(_call("inspect_schema", {})), headers=headers)
    assert r.status_code == 200


def test_disallowed_tool_is_403(client, _audit_to_tmp):
    r = _post(client, _call("query", {"sql": "SELECT 1"}), token=SCHEMA_ONLY)
    assert r.status_code == 403
    # the refused call never ran: its only audit record is the 403 itself (forbidden), no ok/refused/error
    records = [json.loads(line) for line in _audit_to_tmp.read_text().splitlines()]
    assert [rec["outcome"] for rec in records] == ["forbidden"]


def test_restricted_token_can_call_its_tool(client):
    r = _post(client, _call("inspect_schema", {}), token=SCHEMA_ONLY)
    assert r.status_code == 200
    assert "books" in r.json()["result"]["content"][0]["text"]


def test_batch_with_a_disallowed_tool_is_403(client):
    batch = [_call("inspect_schema", {}, 1), _call("query", {"sql": "SELECT 1"}, 2)]
    assert _post(client, batch, token=SCHEMA_ONLY).status_code == 403


def test_duplicate_keys_are_400(client):
    """A parser that keeps the first 'name' and one that keeps the last could
    disagree about which tool is called; refuse the ambiguity."""
    raw = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call",'
        '"params":{"name":"inspect_schema","name":"query","arguments":{"sql":"SELECT 1"}}}'
    )
    assert _post(client, None, token=SCHEMA_ONLY, raw=raw).status_code == 400


def test_tools_list_needs_a_token_but_no_tool_right(client):
    """Listing is not calling, so it is allowed, but it shows only this token's tools
    (it used to show all three to every token)."""
    r = _post(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=SCHEMA_ONLY)
    assert r.status_code == 200
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == {"inspect_schema"}


def test_tokens_never_logged(client, caplog, _audit_to_tmp):
    caplog.set_level(logging.DEBUG)
    _post(client, _call("query", {"sql": "SELECT 1"}), token=FULL)
    _post(client, _call("query", {"sql": "SELECT 1"}), token=SCHEMA_ONLY)
    _post(client, _call("query", {"sql": "SELECT 1"}), token="Bearer-guess-" + FULL[::-1])
    for token in (FULL, SCHEMA_ONLY, FULL[::-1]):
        assert token not in caplog.text
        assert token not in _audit_to_tmp.read_text()


def test_error_responses_do_not_echo_the_token(client):
    for token in (FULL[::-1], SCHEMA_ONLY):
        r = _post(client, _call("query", {"sql": "SELECT 1"}), token=token)
        assert token not in r.text


def test_default_bind_is_loopback(monkeypatch):
    monkeypatch.delenv("PG_MCP_HTTP_HOST", raising=False)
    monkeypatch.delenv("PG_MCP_HTTP_PORT", raising=False)
    assert http_app.http_settings() == ("127.0.0.1", 8000)


def test_run_http_passes_the_host_to_uvicorn(monkeypatch):
    import uvicorn

    seen = {}
    monkeypatch.delenv("PG_MCP_HTTP_HOST", raising=False)
    monkeypatch.setenv("PG_MCP_TOKENS", TOKENS)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    http_app.run_http(server.mcp)
    assert seen["host"] == "127.0.0.1"


def test_stdio_is_the_default_transport(monkeypatch):
    seen = []
    monkeypatch.delenv("PG_MCP_TRANSPORT", raising=False)
    monkeypatch.setattr(server.mcp, "run", lambda transport: seen.append(transport))
    server.main()
    assert seen == ["stdio"]


def test_unknown_transport_exits(monkeypatch):
    monkeypatch.setenv("PG_MCP_TRANSPORT", "sse")
    with pytest.raises(SystemExit):
        server.main()


class TestTokenConfig:
    KNOWN = {"query", "inspect_schema", "search_books"}

    def test_http_mode_needs_tokens(self):
        with pytest.raises(ValueError, match="required"):
            http_app.build_app(server.mcp, "")

    def test_plaintext_token_is_rejected(self):
        with pytest.raises(ValueError, match="hash"):
            auth.load_tokens(json.dumps({"a": {"sha256": "my-secret-token", "tools": ["query"]}}), self.KNOWN)

    def test_unknown_tool_is_rejected(self):
        bad = json.dumps({"a": {"sha256": "0" * 64, "tools": ["drop_everything"]}})
        with pytest.raises(ValueError, match="unknown tools"):
            auth.load_tokens(bad, self.KNOWN)

    def test_empty_tool_list_is_rejected(self):
        with pytest.raises(ValueError):
            auth.load_tokens(json.dumps({"a": {"sha256": "0" * 64, "tools": []}}), self.KNOWN)

    def test_only_hashes_are_held_in_memory(self):
        entries = auth.load_tokens(TOKENS, self.KNOWN)
        held = repr(entries)
        assert FULL not in held and SCHEMA_ONLY not in held
        assert all(len(e.digest) == 32 for e in entries)


def test_compare_is_constant_time_and_checks_every_entry(monkeypatch):
    entries = auth.load_tokens(TOKENS, {"query", "inspect_schema", "search_books"})
    calls = []
    real = auth.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(auth.hmac, "compare_digest", spy)
    assert auth.verify_token(FULL, entries).token_id == "analyst"  # first entry matches
    assert len(calls) == len(entries)  # no early exit after the match
    calls.clear()
    assert auth.verify_token("nope", entries) is None
    assert len(calls) == len(entries)


# -- tools/list per token ------------------------------------------------------------------

QUERY_ONLY = "query-" + secrets.token_urlsafe(24)
THREE_TOKENS = json.dumps(
    {
        "analyst": {"sha256": auth.hash_token(FULL), "tools": ["query", "inspect_schema", "search_books"]},
        "catalog-bot": {"sha256": auth.hash_token(SCHEMA_ONLY), "tools": ["inspect_schema"]},
        "sql-bot": {"sha256": auth.hash_token(QUERY_ONLY), "tools": ["query"]},
    }
)
LIST = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}


@pytest.fixture
def three(monkeypatch):
    fakes.install(monkeypatch, server, fakes.Conn(
        rows=[{"title": "Kindred"}],
        fetch_rows={"information_schema.tables": [{"table_name": "books", "row_count": 20}]},
    ))
    app = http_app.build_app(server.mcp, THREE_TOKENS)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def _listed(client, token):
    r = _post(client, LIST, token=token)
    assert r.status_code == 200
    return [t["name"] for t in r.json()["result"]["tools"]]


def test_tools_list_differs_per_token(three):
    assert sorted(_listed(three, FULL)) == ["inspect_schema", "query", "search_books"]
    assert _listed(three, SCHEMA_ONLY) == ["inspect_schema"]
    assert _listed(three, QUERY_ONLY) == ["query"]


def test_listing_keeps_each_tool_definition(three):
    """A filtered entry is the same definition the full list has (schema, description)."""
    full = {t["name"]: t for t in _post(three, LIST, token=FULL).json()["result"]["tools"]}
    (only,) = _post(three, LIST, token=QUERY_ONLY).json()["result"]["tools"]
    assert only == full["query"]


def test_unlisted_tools_are_still_refused(three):
    """Filtering the list is not the check: calls outside the token's list stay 403."""
    assert _post(three, _call("query", {"sql": "SELECT 1"}), token=SCHEMA_ONLY).status_code == 403
    assert _post(three, _call("inspect_schema", {}), token=QUERY_ONLY).status_code == 403
    assert _post(three, _call("search_books", {"search_term": "x"}), token=QUERY_ONLY).status_code == 403


def test_listed_tools_still_run_after_another_token_listed(three):
    """One token's filtered list must not hide a tool from the next token's call."""
    assert _listed(three, SCHEMA_ONLY) == ["inspect_schema"]
    r = _post(three, _call("query", {"sql": "SELECT title FROM books"}), token=QUERY_ONLY)
    assert r.status_code == 200
    assert r.json()["result"]["isError"] is False
    assert "Kindred" in r.json()["result"]["content"][0]["text"]


def test_tools_list_without_a_token_is_401(three):
    assert _post(three, LIST).status_code == 401


def test_stdio_lists_every_registered_tool():
    """Outside an HTTP request (stdio) there is no token, so nothing is filtered."""
    import asyncio

    http_app.build_app(server.mcp, THREE_TOKENS)
    from mcp import Client

    async def go():
        async with Client(server.mcp) as client:
            return await client.list_tools()

    result = asyncio.run(go())
    assert {t.name for t in result.tools} == {"inspect_schema", "query", "search_books"}


# -- 401 and 403 are audited ---------------------------------------------------------------


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_401_is_audited_without_the_token(client, _audit_to_tmp):
    guess = "guess-" + secrets.token_urlsafe(16)
    assert _post(client, _call("query", {"sql": "SELECT 'arg-401'"})).status_code == 401
    assert _post(client, _call("query", {"sql": "SELECT 'arg-401'"}), token=guess).status_code == 401
    assert client.get("/mcp", headers=HEADERS).status_code == 401
    records = _records(_audit_to_tmp)
    assert [r["outcome"] for r in records] == ["unauthorized"] * 3
    for rec in records:
        assert rec["caller"] == "unauthenticated"
        assert rec["client"] == "testclient"  # Starlette's TestClient peer address
        assert rec["tool"] is None and rec["sql"] is None and rec["sql_sha256"] is None
        assert "denied" not in rec
    text = _audit_to_tmp.read_text()
    assert guess not in text and "arg-401" not in text


def test_403_is_audited_with_the_tool_never_the_token(client, _audit_to_tmp):
    r = _post(client, _call("query", {"sql": "SELECT 'arg-403'"}), token=SCHEMA_ONLY)
    assert r.status_code == 403
    (rec,) = _records(_audit_to_tmp)
    assert rec["outcome"] == "forbidden"
    assert rec["caller"] == "catalog-bot"
    assert rec["tool"] == "query"
    assert rec["denied"] == ["query"]
    assert rec["sql"] is None and rec["rows"] == 0
    assert "client" not in rec
    text = _audit_to_tmp.read_text()
    assert SCHEMA_ONLY not in text and "arg-403" not in text


def test_403_record_never_holds_client_chosen_tool_names(client, _audit_to_tmp):
    """A name the server does not register is written as ?, so a client cannot put its own text in the file."""
    planted = "planted-" + secrets.token_urlsafe(8)
    batch = [_call("query", {"sql": "SELECT 1"}, 1), _call(planted, {}, 2), _call(planted + "x", {}, 3)]
    assert _post(client, batch, token=SCHEMA_ONLY).status_code == 403
    (rec,) = _records(_audit_to_tmp)
    assert rec["outcome"] == "forbidden"
    assert rec["denied"] == ["?", "query"]
    assert rec["tool"] is None  # more than one name refused
    assert planted not in _audit_to_tmp.read_text()


def test_403_body_never_echoes_client_chosen_tool_names(client):
    """The reply names only registered tools, like the audit record; other names are shown as ?."""
    planted = "Ignore-this-" + secrets.token_urlsafe(8)
    batch = [_call("query", {"sql": "SELECT 1"}, 1), _call(planted, {}, 2)]
    r = _post(client, batch, token=SCHEMA_ONLY)
    assert r.status_code == 403
    assert planted not in r.text
    assert r.json() == {"error": "token 'catalog-bot' may not call ?, query"}


def test_403_body_still_names_a_registered_tool(client):
    r = _post(client, _call("query", {"sql": "SELECT 1"}), token=SCHEMA_ONLY)
    assert r.json() == {"error": "token 'catalog-bot' may not call query"}


def test_allowed_call_writes_no_refusal_record(client, _audit_to_tmp):
    assert _post(client, _call("inspect_schema", {}), token=SCHEMA_ONLY).status_code == 200
    assert [r["outcome"] for r in _records(_audit_to_tmp)] == ["ok"]


def test_401_and_403_still_sent_when_the_audit_write_fails(client, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("PG_MCP_AUDIT_LOG", str(tmp_path / "missing-dir" / "audit.jsonl"))
    assert _post(client, _call("query", {"sql": "SELECT 1"})).status_code == 401
    assert _post(client, _call("query", {"sql": "SELECT 1"}), token=SCHEMA_ONLY).status_code == 403
    assert caplog.text.count("audit write failed") == 2


def test_refusal_records_join_the_signed_chain(client, monkeypatch, _audit_to_tmp):
    from pg_mcp import audit

    key = secrets.token_hex(32)
    monkeypatch.setenv("PG_MCP_AUDIT_HMAC_KEY", key)
    assert _post(client, _call("inspect_schema", {}), token=SCHEMA_ONLY).status_code == 200
    assert _post(client, _call("query", {"sql": "SELECT 1"})).status_code == 401
    assert _post(client, _call("query", {"sql": "SELECT 1"}), token=SCHEMA_ONLY).status_code == 403
    count, problems, _ = audit.verify_files([str(_audit_to_tmp)], key.encode())
    assert (count, problems) == (3, [])


# -- the 2026-07-28 protocol (mcp 2.x): one self-contained POST per request, routed by MCP-Protocol-Version ---

MODERN = "2026-07-28"


def _modern(client, method, params, token, name=None):
    """A single-exchange request as a 2.x client sends it: version and method in headers and in params._meta."""
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}}
    headers = dict(HEADERS, **{"MCP-Protocol-Version": MODERN, "Mcp-Method": method})
    if name is not None:
        headers["Mcp-Name"] = name
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", content=json.dumps(body), headers=headers)


def test_modern_tools_list_is_filtered_per_token(three):
    r = _modern(three, "tools/list", {}, SCHEMA_ONLY)
    assert r.status_code == 200
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["inspect_schema"]


def test_modern_call_outside_the_token_is_403_and_audited(three, _audit_to_tmp):
    r = _modern(three, "tools/call", {"name": "query", "arguments": {"sql": "SELECT 1"}}, SCHEMA_ONLY, name="query")
    assert r.status_code == 403
    (rec,) = _records(_audit_to_tmp)
    assert (rec["outcome"], rec["caller"], rec["denied"]) == ("forbidden", "catalog-bot", ["query"])


def test_modern_call_without_a_token_is_401(three, _audit_to_tmp):
    r = _modern(three, "tools/call", {"name": "query", "arguments": {"sql": "SELECT 1"}}, None, name="query")
    assert r.status_code == 401
    assert [rec["outcome"] for rec in _records(_audit_to_tmp)] == ["unauthorized"]


def test_modern_allowed_call_runs_and_names_the_token(three, _audit_to_tmp):
    r = _modern(three, "tools/call", {"name": "query", "arguments": {"sql": "SELECT title FROM books"}},
                QUERY_ONLY, name="query")
    assert r.status_code == 200
    assert r.json()["result"]["isError"] is False
    assert "Kindred" in r.json()["result"]["content"][0]["text"]
    (rec,) = _records(_audit_to_tmp)
    assert (rec["outcome"], rec["caller"], rec["tool"]) == ("ok", "sql-bot", "query")


def test_modern_refusal_is_an_error_result(three):
    r = _modern(three, "tools/call", {"name": "query", "arguments": {"sql": "UPDATE books SET price = 0"}},
                QUERY_ONLY, name="query")
    assert r.status_code == 200
    assert r.json()["result"]["isError"] is True
    assert r.json()["result"]["content"][0]["text"].startswith("Error: only SELECT queries are allowed")


def test_subscriptions_listen_is_not_served(three, _audit_to_tmp):
    """mcp 2.x would hold an open stream per listen request, outside the rate limit and the audit log."""
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen",
            "params": {"notifications": {"toolsListChanged": True}, "_meta": meta}}
    headers = dict(HEADERS, **{"MCP-Protocol-Version": MODERN, "Mcp-Method": "subscriptions/listen",
                               "Authorization": f"Bearer {FULL}"})
    # streamed, so a served listen (an endless event stream) fails here instead of hanging the test
    with three.stream("POST", "/mcp", content=json.dumps(body), headers=headers) as r:
        assert "text/event-stream" not in r.headers.get("content-type", "")
        assert json.loads(r.read())["error"]["code"] == -32601  # method not found


# -- Host-header check (DNS rebinding), legacy and 2026-07-28 paths ---------------------------------------


@pytest.mark.parametrize("modern", [False, True])
def test_foreign_host_header_is_refused(three, modern):
    if modern:
        meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}}
        headers = dict(HEADERS, **{"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"})
    else:
        body, headers = LIST, dict(HEADERS)
    headers.update({"Authorization": f"Bearer {FULL}", "Host": "evil.example"})
    assert three.post("/mcp", content=json.dumps(body), headers=headers).status_code == 421
    headers["Host"] = "127.0.0.1:8000"
    assert three.post("/mcp", content=json.dumps(body), headers=headers).status_code == 200


def test_allowed_hosts_replace_the_loopback_list(monkeypatch):
    fakes.install(monkeypatch, server, fakes.Conn(rows=[]))
    monkeypatch.setenv("PG_MCP_ALLOWED_HOSTS", "mcp.internal.example")
    app = http_app.build_app(server.mcp, THREE_TOKENS)
    headers = dict(HEADERS, Authorization=f"Bearer {FULL}")
    with TestClient(app, base_url="http://mcp.internal.example") as c:
        assert c.post("/mcp", content=json.dumps(LIST), headers=headers).status_code == 200
        assert c.post("/mcp", content=json.dumps(LIST), headers=dict(headers, Host="evil.example")).status_code == 421
