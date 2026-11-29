# Claims audit, 2026-11-29

Scope: README.md, SECURITY.md, docs/architecture.md, docs/audit-log.md, docs/aws-rds.md, docs/load/concurrency-2026-11-28.md and the six cards in docs/cards, read against the code on `main` at `e82b2e0`. Verdicts: true means the claim matches the code, with evidence as file:line, a test name or a CI run ID; false means the code says otherwise; outdated means it was true for an earlier commit; unverifiable means nothing in the repo or a CI run can confirm it. Run locally on Python 3.13 in a fresh venv (mcp 1.30.0, sqlglot 30.35.0, asyncpg 0.32.0): `python -m pytest -m "not integration"` gave 240 passed, 166 deselected; `ruff check src/ tests/` passed; `scripts/run_integration.sh` against a throwaway Homebrew Postgres 16.14 cluster on a private port gave 123 passed (bookstore) and 42 passed (clinic, generic mode), the same counts as CI run 46215864035. The README agent session, the generic-mode quick start, the HTTP token commands (401 without a token, a `query` call with one, startup refused for a `search_books` token in generic mode) and the audit file mode `0600` were reproduced on that cluster. Not run: `docker compose` (Docker is not installed here; the same seed files were loaded with psql instead), `mcp dev` (needs the MCP Inspector), and the load harness (a 15 s x 8 level run per mode; its report is a dated measurement).

Claims checked: 64. True: 52. Fixed (false or outdated): 9. Removed or softened (unverifiable): 3.

| # | Where | Claim | Verdict | Evidence | Action |
|---|---|---|---|---|---|
| 1 | README intro | Two generic tools plus `search_books`, which `PG_MCP_BOOKSTORE_TOOLS=0` turns off | true | server.py:529-545, test_generic_server_has_only_the_generic_tools | none |
| 2 | README intro | Read-only transaction and a role that can only SELECT three tables | true | server.py:392, seed/init.sql:95, tests/integration/test_privileges.py | none |
| 3 | README intro | CI on `main` passes lint, unit and integration against `postgres:16`, run 46032659838 | outdated | run 46032659838 is on `af54df7` (Nov 27); latest main run 46215864035 on `e82b2e0` passed lint, test, integration | fixed: cites run 46215864035 |
| 4 | README and architecture diagram | stdio default, HTTP on 127.0.0.1:8000/mcp behind bearer auth (401, 403) | true | server.py:570-579, http_app.py:12-13, auth.py:117-171 | none |
| 5 | README and architecture diagram | Keyword blocklist, then sqlglot (one SELECT, no data-modifying CTE, no SELECT INTO, no FOR UPDATE, no side-effect functions) | true | server.py:119-122, sql_guard.py:26-111 | none |
| 6 | README and architecture diagram | `BEGIN READ ONLY` + `SET LOCAL statement_timeout`; cursor stops at `QUERY_ROW_LIMIT` (max 500) and `QUERY_MAX_BYTES` | true | server.py:68, 392-412 | none |
| 7 | README and architecture diagram | Fence with a random block id per response; audit with literals as `?` and sha256; result withheld if the write fails | true | output.py:28-39, audit.py:29-68, server.py:186-191 | none |
| 8 | README and architecture diagram, CI box | Unit tests listed as eight files | outdated | `pytest -m "not integration"` also runs tests/test_inspect_schema.py and tests/test_concurrency.py | fixed: both files added |
| 9 | README and architecture diagram, CI box | Integration runs test_containment.py and test_privileges.py | outdated | tests/integration/test_concurrency.py also runs (run 46215864035: 123 passed) | fixed: test_concurrency.py added; seeding shown as scripts/run_integration.sh |
| 10 | README and architecture diagram, CI box | Clinic database seeded, generic mode with `PG_MCP_INTEGRATION=clinic`, `PG_MCP_BOOKSTORE_TOOLS=0` | true | scripts/run_integration.sh:27-43, ci.yml:73 | none |
| 11 | README Tools | `inspect_schema` lists visible tables with row counts or describes one table | true | server.py:307-353, tests/test_inspect_schema.py | none |
| 12 | README Tools | `search_books` absent from `tools/list` when the flag is off | true | test_env_flag_off_at_import_drops_search_books; reproduced locally | none |
| 13 | README Tools | Database output sits between a fixed header and end line | true | output.py:13-14, 31-32, test_a_row_cannot_close_the_fence | none |
| 14 | README agent session | inspect_schema shows authors 8, books 20, genres 5 | true | reproduced on seed/init.sql | none |
| 15 | README agent session | search_books("Octavia", 4.5) returns Kindred and Parable of the Sower with those prices and ISBNs | true | reproduced on seed/init.sql | none |
| 16 | README agent session | Genre price query returns the five rows shown | true | reproduced on seed/init.sql | none |
| 17 | README agent session | `query_to_xml` is refused with "function query_to_xml() is not allowed" | true | sql_guard.py:71, 109; reproduced | none |
| 18 | README security table | Each cited test exists (blocklist, containment, privileges, timeout, caps, fence, audit, HTTP) | true | all 50 cited test names resolve in tests/ | none |
| 19 | README security table | Role `mcp_readonly` revokes `pg_terminate_backend`, `pg_cancel_backend`, `pg_notify`, `pg_logical_emit_message`, TEMP | true | seed/init.sql:98-121 | none |
| 20 | README security table | `clinic_readonly`: same grants and revokes; `billing_notes` unreadable and unlisted | true | seed/sample_clinic.sql:81-107; reproduced (42501, not listed) | none |
| 21 | README and SECURITY | The corpus runs in CI against `postgres:16` and the job fails if a case gets through | true | ci.yml:38-73, tests/integration/test_containment.py | none |
| 22 | README | Concurrency 1 to 400 callers checked by scripts/load/harness.py | unverifiable | dated report; harness not rerun here | none: already scoped as a dated one-laptop measurement |
| 23 | README Monitoring | Nightly at 06:00 UTC | false | security-drift.yml:11 is `7 6 * * *` (06:07 UTC) | fixed: 06:07 UTC, with a note that scheduled runs can start late |
| 24 | README Monitoring | Against `postgres:16` and `postgres:latest`, same script as CI | true | security-drift.yml:38-39, 89-92 | none |
| 25 | README Monitoring | Job summary with server version and digest; one `drift` issue "Security drift detected"; latest-only failure marked as new major; clean run comments | true | security-drift.yml:82-112, scripts/drift_report.sh:19-110; run 46156988182 | none |
| 26 | README Modes | stdio is the default transport | true | test_stdio_is_the_default_transport | none |
| 27 | README Modes | Token and hash commands, then `PG_MCP_TRANSPORT=http` serves | true | reproduced: 401 without token, 200 with it | none |
| 28 | README Modes | Generic mode token naming `search_books` stops startup | true | test_http_token_naming_an_unregistered_tool_fails_at_startup; reproduced | none |
| 29 | README Modes | 401, 403, constant time, never logged, never echoed, token ID as audit caller | true | tests/test_http_auth.py test names as cited | none |
| 30 | README Modes | Default bind 127.0.0.1; `PG_MCP_ALLOWED_HOSTS` turns on the Host check for other binds | true | http_app.py:12-17, 29-36, test_default_bind_is_loopback | none |
| 31 | README Audit log | One line per call, default `./pg-mcp-audit.jsonl`, created 0600, refusals, errors, cancels included | true | audit.py:18-22, 86; test_every_tool_writes_a_record, test_audit_file_is_private | none |
| 32 | README Audit log | Redaction rules and the five cited tests | true | sql_guard.py:116-175, tests/test_audit.py | none |
| 33 | README Quick start | Compose runs Postgres 16 on 127.0.0.1, seeded with 20 books and the role; init.sql only on a fresh volume | true | docker-compose.yml:3-13, seed/init.sql | none (compose not run locally) |
| 34 | README Quick start | `mcp dev src/pg_mcp/server.py` | true | `mcp dev --help` exists in mcp[cli] 1.30.0; Inspector not launched | none |
| 35 | README Generic mode | Clinic lists appointments 10, clinicians 4, patients 6 | true | reproduced; test_quick_start_over_stdio | none |
| 36 | README Tests | "the same commands CI runs" | outdated | CI installs `-e . pytest` and runs `scripts/run_integration.sh` with `-m integration`; README commands need `POSTGRES_PASSWORD` exported | fixed: "equivalent to what CI runs", names the script, says to export the password |
| 37 | README Configuration | `PG_*` defaults localhost, 5432, bookstore, mcp_readonly, mcp_readonly; libpq fallbacks | true | server.py:22-37, test_libpq_fallbacks | none |
| 38 | README Configuration | `PG_MCP_BOOKSTORE_TOOLS` default on; 0/false/no/off; other values stop startup | true | server.py:49-66 | none |
| 39 | README Configuration | `PG_SSLMODE` values passed to asyncpg | true | server.py:27, 38-43, test_sslmode_passed_to_asyncpg | none |
| 40 | README Configuration | `QUERY_ROW_LIMIT` 100, hard cap 500 | true | server.py:68 | none |
| 41 | README Configuration | `QUERY_MAX_BYTES` 200000, floor 1024 | true | server.py:71, test_default_byte_cap | none |
| 42 | README Configuration | `STATEMENT_TIMEOUT_MS` 5000 | true | server.py:69 | none |
| 43 | README Configuration | `PG_MCP_POOL_MIN` 1, 0 to 50, at most max | true | server.py:100-102 | none |
| 44 | README Configuration | `PG_MCP_POOL_MAX` 5 stdio, 10 http, 1 to 50 | true | server.py:80-81, 99, test_pool_defaults_stdio, test_pool_defaults_http | none |
| 45 | README Configuration | `PG_MCP_POOL_ACQUIRE_TIMEOUT_S` 10, busy error and `pool_timeout` audit line | true | server.py:82-83, 104-113, 199-202, test_pool_timeout_is_a_generic_error_with_an_audit_line | none |
| 46 | README Configuration | `PG_MCP_AUDIT_LOG`, `PG_MCP_TRANSPORT`, HTTP host and port, `PG_MCP_TOKENS`, `PG_MCP_ALLOWED_HOSTS` defaults | true | audit.py:18-22, server.py:571, http_app.py:12-29, auth.py:41-42 | none |
| 47 | README RDS | Not verified, no AWS code | true | no AWS code in src/; docs/aws-rds.md status line | none |
| 48 | README About | "Every claim in this README links to code, a test, a benchmark, a CI run or a live deployment" | unverifiable | personal lines (certifications, degree, role) are not code claims | softened: "Every technical claim" |
| 49 | README About | Merged SHAP fix, open PRs to SHAP and the Claude Agent SDK | true | GitHub: shap/shap PR merged 2026-09-01; open PRs in shap/shap and anthropics/claude-agent-sdk-python | none |
| 50 | SECURITY layers 1 to 11 | Each layer and its cited test | true | tests named in the table all resolve; layer 7 test_pool_reset_clears_session_state; layer 11 FastMCP enables the Host check for a 127.0.0.1 host (mcp/server/fastmcp/server.py:191-195) | none |
| 51 | SECURITY | Corpus cases the database alone would run are in `DB_ALLOWS_CONTAINED_ELSEWHERE` | true | tests/sql_corpus.py:120 (5 cases) | none |
| 52 | SECURITY Nov 4 findings | Fixed in `7349a42` and `397b401` with the cited tests | true | tests exist; commits in history | none |
| 53 | SECURITY Nov 28 findings | Pool race, cancelled calls, error byte cap fixed with the cited tests | true | server.py:216-233, 193-196, 203-211; tests/test_concurrency.py | none |
| 54 | SECURITY residual risks | Load: "across up to 5 pooled connections" | outdated | pool max is `PG_MCP_POOL_MAX`, default 5 stdio and 10 HTTP, up to 50 (server.py:80-81) | fixed: names `PG_MCP_POOL_MAX` and its limits |
| 55 | SECURITY residual risks | Code pins `mcp<2` | true | pyproject.toml:7 | none |
| 56 | docs/architecture.md notes | Only `query` runs READ ONLY; 413 over 1 MB; 400 on duplicate keys; caller `stdio` | true | server.py:392, auth.py:24, 147-153, server.py:141-152 | none |
| 57 | docs/architecture.md notes | Compose runs `postgres:16-alpine` on 127.0.0.1 | true | docker-compose.yml:3, 10 | none |
| 58 | docs/audit-log.md | Field list, outcomes (ok, refused, error, cancelled, pool_timeout), never-written list | true | audit.py:29-68, server.py:186-213 | none |
| 59 | docs/aws-rds.md | Unverified plan; `PG_SSLMODE` or `PGSSLMODE` | true | server.py:38; status line already says unverified | none |
| 60 | docs/load report | "The pool size is fixed at 5 in `server.py` (now the constant `POOL_MAX_SIZE`)" | outdated | now `PG_MCP_POOL_MAX` (server.py:99) | fixed: says it was fixed at 5 at test time |
| 61 | docs/load report | "Nothing errors" under overload; "at most 5 calls" hold prefetched rows | outdated | acquire timeout added after the test (server.py:104-113, 241-246); pool size configurable | fixed: note that the numbers predate PR #13; prefetch line names `PG_MCP_POOL_MAX` |
| 62 | docs/load report | REFUSED corpus has 57 cases | true | tests/sql_corpus.py:10 (57 entries) | none |
| 63 | docs/load report | Throughput, latency, RSS and environment figures | unverifiable | one-laptop measurement, not rerun | none: already dated and scoped with its limits |
| 64 | docs/cards (all six) | Code pointers, flowcharts and cited tests | false (one box) | search-books flowchart said every filter is `col >= $n`; `in_stock` uses `=` (server.py:470-478) | fixed: flowchart box names both filters |
