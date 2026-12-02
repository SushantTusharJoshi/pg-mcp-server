"""X-Forwarded-For must not pick the rate-limit key: it is set by the client.

uvicorn trusts X-Forwarded-For from 127.0.0.1 and ::1 by default, and every
client of a loopback-bound server connects from 127.0.0.1. This starts the
real uvicorn server with exactly the settings run_http passes, so uvicorn's
own proxy-headers handling is in the path.
"""

import json
import secrets
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from pg_mcp import auth, http_app, server

TOKEN = "t-" + secrets.token_urlsafe(24)
TOKENS = json.dumps({"agent": {"sha256": auth.hash_token(TOKEN), "tools": ["inspect_schema"]}})
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "inspect_schema", "arguments": {}}}


@pytest.fixture
def live_server(monkeypatch, _audit_to_tmp):
    """run_http's uvicorn settings, served for real on a free loopback port."""
    monkeypatch.setenv("PG_MCP_TOKENS", TOKENS)
    monkeypatch.setenv("PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN", "3")
    monkeypatch.delenv("PG_MCP_HTTP_HOST", raising=False)
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    servers = []

    def fake_run(app, **kwargs):
        kwargs.update(port=port, log_level="warning")
        servers.append(uvicorn.Server(uvicorn.Config(app, **kwargs)))

    monkeypatch.setattr(uvicorn, "run", fake_run)
    http_app.run_http(server.mcp)
    (srv,) = servers
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.02)
    assert srv.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        thread.join(10)


def test_spoofed_forwarded_for_does_not_bypass_the_unauthenticated_limit(live_server, _audit_to_tmp):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "Authorization": "Bearer wrong-token"}
    codes = []
    with httpx.Client(base_url=live_server) as c:
        for i in range(20):
            spoofed = dict(headers, **{"X-Forwarded-For": f"203.0.113.{i}", "X-Real-IP": f"198.51.100.{i}"})
            codes.append(c.post("/mcp", content=json.dumps(CALL), headers=spoofed).status_code)
    assert codes[:3] == [401, 401, 401]
    assert set(codes[3:]) == {429}
    records = [json.loads(x) for x in _audit_to_tmp.read_text().splitlines()]
    clients = {r.get("client") for r in records if r["outcome"] == "rate_limited"}
    assert clients == {"127.0.0.1"}  # the TCP peer, never a header value


def test_run_http_turns_proxy_headers_off(monkeypatch):
    seen = {}
    monkeypatch.setenv("PG_MCP_TOKENS", TOKENS)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    http_app.run_http(server.mcp)
    assert seen["proxy_headers"] is False
    assert seen["forwarded_allow_ips"] == ""
