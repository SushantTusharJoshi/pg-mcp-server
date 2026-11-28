"""PG-F10: libpq-style env fallbacks and PG_SSLMODE."""

import pytest

from pg_mcp import server

KEYS = ["PG_HOST", "PGHOST", "PG_PORT", "PGPORT", "PG_DATABASE", "PGDATABASE", "PG_USER", "PGUSER",
        "PG_PASSWORD", "PGPASSWORD", "PG_SSLMODE", "PGSSLMODE"]


@pytest.fixture
def clean_env(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_defaults(clean_env):
    cfg = server._pg_config()
    assert cfg == {"host": "localhost", "port": 5432, "database": "bookstore",
                   "user": "mcp_readonly", "password": "mcp_readonly"}


def test_libpq_fallbacks(clean_env):
    clean_env.setenv("PGHOST", "db.internal")
    clean_env.setenv("PGPORT", "6543")
    clean_env.setenv("PGUSER", "reader")
    cfg = server._pg_config()
    assert (cfg["host"], cfg["port"], cfg["user"]) == ("db.internal", 6543, "reader")


def test_pg_prefix_wins(clean_env):
    clean_env.setenv("PGHOST", "libpq-host")
    clean_env.setenv("PG_HOST", "pg-host")
    assert server._pg_config()["host"] == "pg-host"


def test_sslmode_passed_to_asyncpg(clean_env):
    clean_env.setenv("PG_SSLMODE", "verify-full")
    assert server._pg_config()["ssl"] == "verify-full"


def test_no_ssl_key_unless_set(clean_env):
    assert "ssl" not in server._pg_config()


def test_bad_sslmode_rejected(clean_env):
    clean_env.setenv("PG_SSLMODE", "yes-please")
    with pytest.raises(ValueError):
        server._pg_config()


# -- pool settings: PG_MCP_POOL_MIN, PG_MCP_POOL_MAX, PG_MCP_POOL_ACQUIRE_TIMEOUT_S ----------

POOL_KEYS = ["PG_MCP_TRANSPORT", "PG_MCP_POOL_MIN", "PG_MCP_POOL_MAX", "PG_MCP_POOL_ACQUIRE_TIMEOUT_S"]


@pytest.fixture
def pool_env(monkeypatch):
    for k in POOL_KEYS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_pool_defaults_stdio(pool_env):
    assert server._pool_config() == (1, 5, 10.0)


def test_pool_defaults_http(pool_env):
    pool_env.setenv("PG_MCP_TRANSPORT", "http")
    assert server._pool_config() == (1, 10, 10.0)


def test_pool_empty_values_mean_defaults(pool_env):
    for k in POOL_KEYS[1:]:
        pool_env.setenv(k, "  ")
    assert server._pool_config() == (1, 5, 10.0)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_pool_settings_override_both_transports(pool_env, transport):
    pool_env.setenv("PG_MCP_TRANSPORT", transport)
    pool_env.setenv("PG_MCP_POOL_MIN", "2")
    pool_env.setenv("PG_MCP_POOL_MAX", "20")
    pool_env.setenv("PG_MCP_POOL_ACQUIRE_TIMEOUT_S", "2.5")
    assert server._pool_config() == (2, 20, 2.5)


@pytest.mark.parametrize(("pool_min", "pool_max"), [("0", "1"), ("1", "1"), ("50", "50"), (" 3 ", " 7 ")])
def test_pool_bounds_accepted(pool_env, pool_min, pool_max):
    pool_env.setenv("PG_MCP_POOL_MIN", pool_min)
    pool_env.setenv("PG_MCP_POOL_MAX", pool_max)
    assert server._pool_config()[:2] == (int(pool_min), int(pool_max))


@pytest.mark.parametrize("value", ["0", "51", "500", "-1", "5.0", "ten", "1_0", "0x10", "+5"])
def test_pool_max_rejected(pool_env, value):
    pool_env.setenv("PG_MCP_POOL_MAX", value)
    with pytest.raises(ValueError, match="PG_MCP_POOL_MAX must be a whole number from 1 to 50"):
        server._pool_config()


@pytest.mark.parametrize("value", ["51", "-1", "1.5", "one"])
def test_pool_min_rejected(pool_env, value):
    pool_env.setenv("PG_MCP_POOL_MIN", value)
    with pytest.raises(ValueError, match="PG_MCP_POOL_MIN must be a whole number from 0 to 50"):
        server._pool_config()


def test_pool_min_above_max_rejected(pool_env):
    pool_env.setenv("PG_MCP_POOL_MIN", "8")
    pool_env.setenv("PG_MCP_POOL_MAX", "4")
    with pytest.raises(ValueError, match=r"PG_MCP_POOL_MIN \(8\) must not exceed PG_MCP_POOL_MAX \(4\)"):
        server._pool_config()


def test_pool_min_checked_against_the_transport_default(pool_env):
    """MIN 8 fits the HTTP default max (10) but not the stdio one (5)."""
    pool_env.setenv("PG_MCP_POOL_MIN", "8")
    with pytest.raises(ValueError, match="must not exceed PG_MCP_POOL_MAX"):
        server._pool_config()
    pool_env.setenv("PG_MCP_TRANSPORT", "http")
    assert server._pool_config()[:2] == (8, 10)


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "soon", "10s"])
def test_pool_acquire_timeout_rejected(pool_env, value):
    pool_env.setenv("PG_MCP_POOL_ACQUIRE_TIMEOUT_S", value)
    with pytest.raises(ValueError, match="PG_MCP_POOL_ACQUIRE_TIMEOUT_S must be a number of seconds greater than 0"):
        server._pool_config()


def test_module_pool_settings_match_the_test_env():
    """The constants get_pool() and the tools use are the parsed settings (CI sets none of them)."""
    assert (server.POOL_MIN_SIZE, server.POOL_MAX_SIZE, server.POOL_ACQUIRE_TIMEOUT_S) == server._pool_config()
