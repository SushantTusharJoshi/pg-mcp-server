"""Rate limits on the HTTP transport: per token, and per client address without a valid token."""

import json
import secrets

import pytest
from starlette.testclient import TestClient

from pg_mcp import auth, http_app, ratelimit, server
from tests import fakes

A = "a-" + secrets.token_urlsafe(24)
B = "b-" + secrets.token_urlsafe(24)
TOKENS = json.dumps(
    {
        "agent-a": {"sha256": auth.hash_token(A), "tools": ["query", "inspect_schema"]},
        "agent-b": {"sha256": auth.hash_token(B), "tools": ["inspect_schema"]},
    }
)
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "inspect_schema", "arguments": {}}}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# -- the token bucket ------------------------------------------------------------------------


def test_bucket_allows_a_burst_then_refuses_with_retry_after():
    clock = Clock()
    limiter = ratelimit.RateLimiter(3, clock)
    assert [limiter.check("k").retry_after for _ in range(3)] == [0, 0, 0]
    assert limiter.check("k").retry_after == 20  # 3 per minute: one more fits after 20 s


def test_bucket_refills_over_time():
    clock = Clock()
    limiter = ratelimit.RateLimiter(60, clock)
    for _ in range(60):
        assert limiter.check("k").retry_after == 0
    assert limiter.check("k").retry_after == 1
    clock.now += 1.0
    assert limiter.check("k").retry_after == 0
    assert limiter.check("k").retry_after == 1


def test_keys_are_independent():
    limiter = ratelimit.RateLimiter(1, Clock())
    assert limiter.check("a").retry_after == 0
    assert limiter.check("a").retry_after > 0
    assert limiter.check("b").retry_after == 0


def test_tracked_keys_are_bounded():
    limiter = ratelimit.RateLimiter(1, Clock(), max_keys=100)
    for i in range(1000):
        limiter.check(f"10.0.{i // 256}.{i % 256}")
    assert len(limiter) == 100


def test_audit_records_are_throttled_per_key():
    """The first 429 is recorded at once; later ones are counted, not written, while the key stays over."""
    clock = Clock()
    limiter = ratelimit.RateLimiter(1, clock)
    limiter.check("k")
    assert limiter.check("k").flush == (("k", 1),)
    assert [limiter.check("k").flush for _ in range(5)] == [()] * 5
    clock.now += ratelimit.RECORD_INTERVAL_S - 1
    assert limiter.check("k").flush == ()  # still within the minute
    clock.now += 1
    allowed = limiter.check("k")  # refilled: allowed, and the 6 counted are written
    assert (allowed.retry_after, allowed.flush) == (0, (("k", 6),))


def test_next_allowed_request_flushes_the_count():
    clock = Clock()
    limiter = ratelimit.RateLimiter(1, clock)
    limiter.check("k")
    flushed = [limiter.check("k").flush for _ in range(10)]
    clock.now += 60  # refilled
    allowed = limiter.check("k")
    assert allowed.retry_after == 0
    total = sum(n for f in [*flushed, allowed.flush] for _, n in f)
    assert total == 10


def test_quiet_keys_are_flushed_by_the_sweep():
    clock = Clock()
    limiter = ratelimit.RateLimiter(1, clock)
    limiter.check("quiet")
    limiter.check("quiet")  # recorded at once
    for _ in range(4):
        limiter.check("quiet")  # counted
    clock.now += ratelimit.RECORD_INTERVAL_S
    assert ("quiet", 4) in limiter.check("other").flush  # another key's request runs the sweep
    assert limiter.drain() == []


def test_evicted_keys_are_flushed():
    limiter = ratelimit.RateLimiter(1, Clock(), max_keys=1)
    limiter.check("a")
    limiter.check("a")
    limiter.check("a")  # one written, one counted
    assert limiter.check("b").flush == (("a", 1),)


def test_drain_returns_every_unwritten_count():
    limiter = ratelimit.RateLimiter(1, Clock())
    for key in ("a", "b"):
        for _ in range(4):
            limiter.check(key)  # 1 allowed, 1 written, 2 counted
    assert sorted(limiter.drain()) == [("a", 2), ("b", 2)]
    assert limiter.drain() == []


def test_per_minute_must_be_positive():
    with pytest.raises(ValueError):
        ratelimit.RateLimiter(0)


# -- settings --------------------------------------------------------------------------------


@pytest.fixture
def rate_env(monkeypatch):
    monkeypatch.delenv("PG_MCP_RATE_LIMIT_PER_MIN", raising=False)
    monkeypatch.delenv("PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN", raising=False)
    return monkeypatch


def test_defaults(rate_env):
    assert http_app.rate_limit_settings() == (120, 10)


def test_settings_override(rate_env):
    rate_env.setenv("PG_MCP_RATE_LIMIT_PER_MIN", "600")
    rate_env.setenv("PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN", "1")
    assert http_app.rate_limit_settings() == (600, 1)


@pytest.mark.parametrize("name", ["PG_MCP_RATE_LIMIT_PER_MIN", "PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN"])
@pytest.mark.parametrize("value", ["0", "-1", "100001", "1.5", "lots"])
def test_bad_settings_stop_startup(rate_env, name, value):
    rate_env.setenv(name, value)
    with pytest.raises(ValueError, match=f"{name} must be a whole number from 1 to 100000"):
        http_app.build_app(server.mcp, TOKENS)


# -- over HTTP -------------------------------------------------------------------------------


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def client(monkeypatch, rate_env, clock):
    rate_env.setenv("PG_MCP_RATE_LIMIT_PER_MIN", "3")
    rate_env.setenv("PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN", "2")
    fakes.install(monkeypatch, server, fakes.Conn(
        fetch_rows={"information_schema.tables": [{"table_name": "books", "row_count": 20}]},
    ))
    app = http_app.build_app(server.mcp, TOKENS, clock=clock)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def _post(client, token=None, body=CALL):
    headers = dict(HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", content=json.dumps(body), headers=headers)


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_token_over_its_limit_gets_429_with_retry_after(client, clock):
    assert [_post(client, A).status_code for _ in range(3)] == [200, 200, 200]
    r = _post(client, A)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "20"
    assert A not in r.text
    clock.now += 20
    assert _post(client, A).status_code == 200


def test_limits_are_per_token(client):
    for _ in range(3):
        _post(client, A)
    assert _post(client, A).status_code == 429
    assert _post(client, B).status_code == 200


def test_429_is_audited_without_the_token(client, _audit_to_tmp):
    for _ in range(3):
        _post(client, A)
    for _ in range(4):
        assert _post(client, A).status_code == 429
    limited = [r for r in _records(_audit_to_tmp) if r["outcome"] == "rate_limited"]
    assert len(limited) == 1  # one record per caller per minute, counting the rest
    (rec,) = limited
    assert rec["caller"] == "agent-a"
    assert rec["tool"] is None and rec["sql"] is None
    assert rec["rejected"] == 1
    assert "client" not in rec
    assert A not in _audit_to_tmp.read_text()


def test_rate_limit_applies_before_403(client):
    """A token hammering a tool it may not call is limited too."""
    denied = {**CALL, "params": {"name": "query", "arguments": {"sql": "SELECT 1"}}}
    assert [_post(client, B, denied).status_code for _ in range(3)] == [403, 403, 403]
    assert _post(client, B, denied).status_code == 429


def test_unauthenticated_requests_are_limited_per_client_address(client, _audit_to_tmp):
    assert [_post(client, "wrong-" + secrets.token_urlsafe(8)).status_code for _ in range(2)] == [401, 401]
    r = _post(client)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "30"
    (rec,) = [r for r in _records(_audit_to_tmp) if r["outcome"] == "rate_limited"]
    assert rec["caller"] == "unauthenticated"
    assert rec["client"] == "testclient"  # Starlette's TestClient peer address
    # a valid token from the same address has its own bucket
    assert _post(client, A).status_code == 200


def test_429_still_sent_when_the_audit_write_fails(client, monkeypatch, tmp_path):
    monkeypatch.setenv("PG_MCP_AUDIT_LOG", str(tmp_path / "missing-dir" / "audit.jsonl"))
    for _ in range(2):
        _post(client)
    assert _post(client).status_code == 429


def test_default_limit_lets_normal_traffic_through(monkeypatch, rate_env):
    fakes.install(monkeypatch, server, fakes.Conn(
        fetch_rows={"information_schema.tables": [{"table_name": "books", "row_count": 20}]},
    ))
    app = http_app.build_app(server.mcp, TOKENS, clock=Clock())
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        assert all(_post(c, A).status_code == 200 for _ in range(120))
        assert _post(c, A).status_code == 429


def _total_rejected(path):
    return sum(r["rejected"] for r in _records(path) if r["outcome"] == "rate_limited")


def test_burst_429s_are_all_counted_in_the_audit(monkeypatch, rate_env, clock, _audit_to_tmp):
    """500 unauthenticated requests in 30 s: every 429 ends up in some record's count."""
    rate_env.setenv("PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN", "10")
    app = http_app.build_app(server.mcp, TOKENS, clock=clock)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        codes = []
        for _ in range(500):
            codes.append(_post(c, "wrong").status_code)
            clock.now += 0.06
        refused = codes.count(429)
        assert refused > 400
        assert _total_rejected(_audit_to_tmp) < refused  # throttled while over the limit
        clock.now += 60
        assert _post(c, "wrong").status_code == 401  # allowed again: the count is flushed
        assert _total_rejected(_audit_to_tmp) == refused


def test_unwritten_counts_are_flushed_at_shutdown(monkeypatch, rate_env, clock, _audit_to_tmp):
    rate_env.setenv("PG_MCP_RATE_LIMIT_PER_MIN", "2")
    app = http_app.build_app(server.mcp, TOKENS, clock=clock)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        codes = [_post(c, B).status_code for _ in range(12)]
        assert codes.count(429) == 10
        assert _total_rejected(_audit_to_tmp) == 1
    assert _total_rejected(_audit_to_tmp) == 10
