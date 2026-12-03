# Security

pg-mcp-server gives an AI agent read access to a PostgreSQL database. The agent writes its own SQL, so the design assumes that SQL can be hostile and puts the boundary in Postgres itself. The Python checks refuse early and explain why; they are not what keeps the data safe.

## Threat model

| Who | What they can do | What we protect |
|---|---|---|
| The agent, possibly steered by a prompt injection | Send any SQL text and parameters to `query`, any arguments to the other tools | Data integrity, tables outside the allowlist, other database sessions, server files, availability |
| Whoever can write rows the agent reads | Put instruction-like text in a book title or other column | The agent's next decisions |
| A network client (HTTP mode only) | Send requests to the HTTP endpoint | Tool access without a valid token, tools outside a token's list, availability under a flood of requests |
| Someone who reads the audit file or logs | Read what was recorded | Parameter values, literals in SQL, row data, tokens |

Out of scope: a compromised host or Postgres superuser, and the operator's own choice of what to put in the granted tables.

## Layers, what each stops, and its test

| # | Layer | Stops | Test |
|---|---|---|---|
| 1 | Keyword blocklist (regex) | Obvious DDL/DML and `COPY`, before a connection is used | [`tests/test_server.py`](tests/test_server.py), [`test_query_cap.py::test_blocked_keyword_never_reaches_the_database`](tests/test_query_cap.py), [`tests/test_keyword_literals.py`](tests/test_keyword_literals.py) (review payloads, keywords in literals refused by design) |
| 2 | sqlglot parse ([`sql_guard.py`](src/pg_mcp/sql_guard.py)) | More than one statement; anything but SELECT / WITH ... SELECT; data-modifying CTEs; `SELECT INTO`; `FOR UPDATE`; side-effect, session and dynamic-SQL functions (`pg_notify`, `set_config`, `nextval`, `lo_*`, `dblink*`, advisory locks, `query_to_xml`, and `ts_stat`, `ts_rewrite`, `crosstab`, `crosstab2` to `crosstab4`, `connectby`, which run a text argument as SQL); SQL it cannot parse | [`tests/test_sql_guard.py`](tests/test_sql_guard.py), [`integration/test_containment.py::test_tool_refuses_before_the_database`](tests/integration/test_containment.py) |
| 3 | `BEGIN READ ONLY` transaction, around every tool's SQL (`_read_only` in [`server.py`](src/pg_mcp/server.py)) | Every write, even one hidden from layers 1 and 2 (for example inside `query_to_xml('DEL' \|\| 'ETE ...')`), and any write in the SQL `inspect_schema` and `search_books` send | [`test_containment.py::test_database_alone_rejects`](tests/integration/test_containment.py), [`test_read_only_tools.py::test_write_is_refused_by_the_read_only_transaction`](tests/integration/test_read_only_tools.py), [`tests/test_read_only.py`](tests/test_read_only.py) |
| 4 | Role `mcp_readonly` ([`seed/init.sql`](seed/init.sql)) | Reading any table but `authors`, `genres`, `books`; sequences; `CREATE` and `TEMP`; `pg_terminate_backend`, `pg_cancel_backend`, `pg_notify`, `pg_logical_emit_message`; inherited rights (no role memberships) | [`tests/integration/test_privileges.py`](tests/integration/test_privileges.py) |
| 5 | `SET LOCAL statement_timeout`, in every tool; `STATEMENT_TIMEOUT_MS` below 1 stops startup | Long-running queries such as `pg_sleep(30)`, and slow catalog or search queries | [`test_containment.py::test_pg_sleep_is_cancelled_by_statement_timeout`](tests/integration/test_containment.py), [`test_read_only_tools.py::test_slow_statement_is_cancelled_by_statement_timeout`](tests/integration/test_read_only_tools.py) |
| 6 | Row cap (cursor) and byte cap (`QUERY_MAX_BYTES`); `QUERY_ROW_LIMIT` below 1 stops startup | Huge results, including `LIMIT ALL`, trailing `--`, `UNION ALL`, recursive CTEs and wide rows; a zero or negative setting turning the cap off | [`test_containment.py::test_limit_bypass_attempts_stay_capped`](tests/integration/test_containment.py), [`test_wide_rows_hit_the_byte_cap`](tests/integration/test_containment.py), [`tests/test_output.py`](tests/test_output.py), [`test_config.py::test_server_refuses_to_start_with_a_row_limit_below_one`](tests/test_config.py) |
| 7 | asyncpg pool reset on release | Session settings and advisory locks outliving a call on a pooled connection | [`test_containment.py::test_pool_reset_clears_session_state`](tests/integration/test_containment.py) |
| 8 | Untrusted-data fence ([`output.py`](src/pg_mcp/output.py)) | Database text, including error messages, being mistaken for server or user text; a row faking the end of the block (random id per response) | [`tests/test_output.py`](tests/test_output.py), [`integration/test_injection_row.py`](tests/integration/test_injection_row.py) (a row seeded in Postgres with a fake end fence and instructions, read through `query`, `search_books`, a database error and a real MCP client) |
| 9 | Audit log ([`audit.py`](src/pg_mcp/audit.py), [format](docs/audit-log.md)) | Calls without a record (result withheld if the write fails, rotation included), HTTP `401` and `403` refusals included (`outcome: "unauthorized"` / `"forbidden"`, never the token or the body); values reaching the log; unbounded growth (rotated at `PG_MCP_AUDIT_MAX_BYTES`, `PG_MCP_AUDIT_BACKUPS` kept); with `PG_MCP_AUDIT_HMAC_KEY`, silent edits, deletions, insertions or reordering (each record carries an HMAC-SHA256 chained to the previous one, checked by `python -m pg_mcp.audit`) | [`tests/test_audit.py`](tests/test_audit.py), [`tests/test_audit_integrity.py`](tests/test_audit_integrity.py), [`test_http_auth.py::test_401_is_audited_without_the_token`](tests/test_http_auth.py), [`test_403_is_audited_with_the_tool_never_the_token`](tests/test_http_auth.py) |
| 10 | HTTP bearer tokens ([`auth.py`](src/pg_mcp/auth.py), [`http_app.py`](src/pg_mcp/http_app.py)) | Requests without a valid token (401), tool calls outside a token's list (403), ambiguous bodies (400), token leaks via logs or timing; `tools/list` shows a token only its own tools | [`tests/test_http_auth.py`](tests/test_http_auth.py), [`test_tools_list_differs_per_token`](tests/test_http_auth.py) |
| 11 | Network defaults | Docker Postgres and the HTTP server are bound to `127.0.0.1`; FastMCP's Host-header check stays on | [`test_http_auth.py::test_default_bind_is_loopback`](tests/test_http_auth.py) |
| 12 | HTTP rate limit ([`ratelimit.py`](src/pg_mcp/ratelimit.py)) | One token, or one client address sending requests without a valid token, flooding the server or guessing tokens: over `PG_MCP_RATE_LIMIT_PER_MIN` (default 120 a minute per token) or `PG_MCP_RATE_LIMIT_UNAUTH_PER_MIN` (default 10 a minute per address) the request gets `429` with `Retry-After`, before the 401 and 403 checks, and an audit record `outcome: "rate_limited"` (the first `429` at once; later ones are counted while the caller stays over the limit and written with their count on its next allowed request, by a sweep at most once a minute, on eviction, or at shutdown, so no `429` goes uncounted while the process runs) | [`tests/test_rate_limit.py`](tests/test_rate_limit.py), [`tests/test_proxy_headers.py`](tests/test_proxy_headers.py) (spoofed `X-Forwarded-For` against the real uvicorn server) |

The corpus behind layers 2 to 7 is [`tests/sql_corpus.py`](tests/sql_corpus.py). CI runs it against a `postgres:16` service seeded from `seed/init.sql`, and the job fails if any case gets through. Cases the database alone would run are listed in `DB_ALLOWS_CONTAINED_ELSEWHERE` with the layer that contains them.

### HTTP mode is a simplification

The MCP specification describes OAuth 2.1-based authorization for HTTP transports (an authorization server, protected resource metadata, audience-bound short-lived tokens). HTTP mode here uses static bearer tokens instead: the operator generates a long random token per client and configures only its sha256 and allowed tools in `PG_MCP_TOKENS`. That fits one operator and a few known clients. It is not a substitute for the OAuth flow when clients are third parties.

## Audit findings from Nov 4, 2026

An internal source review of commit `02651e0` found:

| Finding | Status |
|---|---|
| The row cap wrapped agent SQL as `SELECT * FROM (...) LIMIT n`, so a trailing `--` commented the LIMIT out | Fixed in `7349a42`: rows are read from a cursor and reading stops at the cap. Tests: `tests/test_query_cap.py`, `test_limit_bypass_attempts_stay_capped` |
| `mcp_readonly` could call `pg_terminate_backend` and `pg_cancel_backend` (end or cancel other sessions of the same role) and `pg_notify` (send messages) from inside a read-only transaction | Fixed in `7349a42` by `REVOKE EXECUTE ... FROM PUBLIC`. Tests: `test_privileges.py::test_has_no_execute_on_revoked_functions`, `test_calling_revoked_functions_fails` |
| `docker-compose.yml` published Postgres on all interfaces with the superuser password `postgres` | Fixed earlier in `397b401`: bound to `127.0.0.1`, `POSTGRES_PASSWORD` required |

Found while building the corpus for this change and fixed in the same series: `pg_logical_emit_message` was executable by PUBLIC and writes to the WAL from a read-only transaction (now revoked); `GRANT ... ON ALL TABLES` plus default privileges made every future table readable (now three explicit grants).

## Concurrency findings from Nov 28, 2026

A stress test of `67d03f8` with 1 to 400 simultaneous callers, in-process and over HTTP ([`scripts/load/harness.py`](scripts/load/harness.py), report in [`docs/load/concurrency-2026-11-28.md`](docs/load/concurrency-2026-11-28.md)) found:

| Finding | Status |
|---|---|
| `get_pool` checked `_pool is None` and then awaited `create_pool`, so concurrent first calls each opened their own pool. N callers on a cold server held up to N x 5 connections for the life of the process; from about 100 callers Postgres ran out of slots and most calls failed with SQLSTATE 53300 | Fixed: pool creation runs under a lock. Tests: [`test_concurrency.py::test_concurrent_first_calls_share_one_pool`](tests/test_concurrency.py), [`integration/test_concurrency.py::test_cold_start_burst_stays_within_the_pool`](tests/integration/test_concurrency.py) |
| A call cancelled mid-flight (an agent's client timeout, an MCP cancel) left no audit record: `CancelledError` is not an `Exception` | Fixed: such a call is recorded with `outcome: "cancelled"`. Tests: `test_cancelled_call_is_audited`, `test_cancel_during_release_writes_one_record`, `test_cancelled_query_is_audited_and_stopped` |
| A database error quoting a large value (`SELECT repeat('x', 300000)::int`) reached the agent at `QUERY_MAX_BYTES` + 56 bytes: the error header and FastMCP's `Error executing tool ...` prefix were not counted | Fixed: the fenced message is cut to leave room for both. Tests: `test_database_error_response_stays_within_byte_cap`, `test_wide_database_error_stays_within_byte_cap` |

## Residual risks closed on Dec 1, 2026

| Was open | Now |
|---|---|
| `inspect_schema` and `search_books` ran without `BEGIN READ ONLY` and without the statement timeout (only `query` had them) | Every tool runs inside `_read_only` (layers 3 and 5). Tests: [`tests/test_read_only.py`](tests/test_read_only.py), [`integration/test_read_only_tools.py`](tests/integration/test_read_only_tools.py) |
| A zero or negative `QUERY_ROW_LIMIT` turned the row cap off | Below 1 stops startup with a clear error (layer 6); refusing was chosen over clamping to 1 so a typo is seen instead of every query silently returning one row. Tests: [`tests/test_config.py`](tests/test_config.py) |
| `STATEMENT_TIMEOUT_MS=0` turned the timeout off (Postgres reads 0 as none), a negative value broke every call and a non-number crashed at import | A whole number from 1 to 2147483647 is required; anything else stops startup with a clear error, like `QUERY_ROW_LIMIT` (layer 5). Tests: [`test_config.py::test_server_refuses_to_start_with_a_bad_statement_timeout`](tests/test_config.py) |
| `tools/list` was not filtered per token | In HTTP mode it shows only the calling token's tools; calls outside the list are still 403 (layer 10). Tests: [`tests/test_http_auth.py`](tests/test_http_auth.py) |
| There was no rate limit | HTTP mode has in-process per-token and per-address limits with `429` and `Retry-After`, audited (layer 12). Tests: [`tests/test_rate_limit.py`](tests/test_rate_limit.py) |
| The audit file was not rotated or signed | Rotated by size with a configurable count kept, and HMAC-chained when `PG_MCP_AUDIT_HMAC_KEY` is set, with a verify command that reports edited, deleted, inserted and reordered records (layer 9). Tests: [`tests/test_audit_integrity.py`](tests/test_audit_integrity.py) |

## Residual risks

- Reads inside the allowlist are unrestricted. The agent can read every row and column of `authors`, `genres` and `books`. Grant columns or use views if that is too much.
- The fence is a label. It tells a model which text is data; it cannot force the model to ignore instructions in that text.
- Memory: the byte cap trims output, but one very large value (`SELECT repeat('x', 500000000)`) is still built by Postgres and received by the server before trimming. The statement timeout bounds time, not memory.
- Load: a query can use a lot of database CPU for up to `STATEMENT_TIMEOUT_MS`, on each pooled connection (`PG_MCP_POOL_MAX`, default 5 for stdio and 10 for HTTP, at most 50). HTTP mode limits how many requests each token sends a minute (layer 12), not how heavy each one is, and stdio mode has no rate limit. The limit lives in process memory: several server processes behind a load balancer each allow the full rate, a restart resets it, and behind a proxy every client without a valid token shares the proxy's address. `X-Forwarded-For` and `Forwarded` are ignored: `run_http` starts uvicorn with `proxy_headers=False` (uvicorn's default trusts them from `127.0.0.1`, so any local client could pick its own key); the key is always the TCP peer, so all local clients of a loopback-bound server share one address. A `rate_limited` audit record is written at most once a minute per caller; an `unauthorized` (`401`) or `forbidden` (`403`) record is written for every such request, so their number is bounded only by the rate limits above (per address and per token). A flood from many addresses (up to the 10,000 tracked) can still add many lines and, with rotation, push older records out of the kept files. Callers beyond the pool wait for a connection for at most `PG_MCP_POOL_ACQUIRE_TIMEOUT_S` (default 10 s) and then fail with a generic "server is busy" error and an audit line `outcome: "pool_timeout"`, so a pool full of slow queries still blocks new work for up to `STATEMENT_TIMEOUT_MS`; over HTTP a client that disconnects does not cancel its call. Measured limits and settings: [`docs/load/concurrency-2026-11-28.md`](docs/load/concurrency-2026-11-28.md).
- The parser's function denylist cannot be complete. Layers 3 and 4 are the boundary; the denylist only improves refusals.
- The keyword blocklist (layer 1) also matches inside string literals, so a pure read such as `WHERE title ILIKE '%update%'` is refused (fails closed). Night 2 item 3 (skip keywords inside string literals, so `WHERE title ILIKE '%update%'` runs) was not done: a parser-based exception is unsafe with sqlglot, because its tokenizer reads some SQL differently from Postgres. Two review findings on Dec 2, 2026 each hid a real DELETE from both Python layers: a non-ASCII character such as U+00A0 that Postgres reads as part of an identifier next to `$a$`, and `#--` or `/*` after the root operators `|/` and `||/` (the database still stopped both: one statement per call, read-only transaction). A future version could use Postgres's own parser (libpg_query). Until then the blocklist matches literals too and fails closed; bind the text as a parameter instead (`ILIKE $1` with `%update%`). The payloads are kept as regression tests in [`tests/keyword_literal_cases.py`](tests/keyword_literal_cases.py).
- sqlglot may refuse valid Postgres it cannot parse (fails closed), and accepting SQL is not a proof that it is safe.
- The audit record is written after the query runs. When the write fails, the result is withheld, but the query has already executed.
- `sql_sha256` lets someone holding the audit file confirm a guessed SQL string, literals included. Keep the file private (it is created `0600`).
- The audit chain shows edits, deletions and reordering, but not records cut from the end of the newest file or from the start of the oldest (that looks like rotation), and it proves nothing to someone who holds the key, because they can re-sign. Signing is off until `PG_MCP_AUDIT_HMAC_KEY` is set (startup logs one warning). Rotation drops the oldest file after `PG_MCP_AUDIT_BACKUPS`; ship the files elsewhere, with the last `sig` the verify command prints, if you need longer retention or protection against truncation. Several server processes may share one audit file: each write holds an exclusive `flock` on `<path>.lock` (no symlinks; the wait gives up after `PG_MCP_AUDIT_LOCK_TIMEOUT_S`, default 2 s, and the result is withheld) and reads the chain head from disk under it, so their records form one chain (re-reading was chosen over refusing a second writer at startup: it keeps every record and a valid chain without making a second instance, such as an HTTP server next to an stdio session on the default path, fail). This needs `flock` (Linux, macOS); elsewhere, use one writer per file.
- HTTP tokens do not expire, changing them needs a restart, and the server does not terminate TLS. Put a TLS proxy in front for anything beyond loopback.
- In stdio mode the only identity check is the local operating-system user.
- Unqualified table names resolve through `search_path`. `mcp_readonly` has no `CREATE` anywhere (tested), so it cannot plant objects, but another role that can create objects in a schema earlier in the path could.
- `seed/init.sql` runs only on a fresh volume. After upgrading, run `docker compose down -v` once.
- The seed password for `mcp_readonly` is a demo value. Change it outside local use.
- Amazon RDS is not tested. On RDS the master user may not be allowed to revoke rights on `pg_catalog` functions; see [docs/aws-rds.md](docs/aws-rds.md).
- Follow-up: migrate to the mcp 2.x SDK; this code pins `mcp<2`.

## Reporting a vulnerability

Please do not open a public issue with details. Use GitHub's private vulnerability reporting for this repository (Security tab, "Report a vulnerability"). If that button is not shown, open an issue titled "security contact" with no details, and the maintainer will reply with a private channel.
