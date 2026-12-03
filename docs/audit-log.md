# Audit log

Every tool call (`inspect_schema`, `query`, `search_books`) appends one JSON object on one line to the audit file. Refused, failed and cancelled calls are recorded too, and so are HTTP requests refused by the rate limit (`429`), for a missing or wrong token (`401`) or for a tool outside the token's list (`403`).

- Path: `PG_MCP_AUDIT_LOG`, default `pg-mcp-audit.jsonl` in the server's working directory.
- The file is created with mode `0600` and only ever appended to; rotated copies keep that mode.
- Rotated by size and, with a key, signed as a chain: see [Rotation and signing](#rotation-and-signing).
- If a record cannot be written, the tool returns `Error: the audit record could not be written, so the result is withheld.` instead of the result, as an MCP error result (`isError: true`). A call that already failed still raises its error.

Code: [`src/pg_mcp/audit.py`](../src/pg_mcp/audit.py) (record and writer), `redact_sql` in [`src/pg_mcp/sql_guard.py`](../src/pg_mcp/sql_guard.py). Tests: [`tests/test_audit.py`](../tests/test_audit.py).

## Fields

| Field | Type | Meaning |
|---|---|---|
| `ts` | string | UTC time the record was written, ISO 8601 with milliseconds |
| `tool` | string or null | `inspect_schema`, `query` or `search_books`; null on a `rate_limited` or `unauthorized` record (refused before any tool ran); on a `forbidden` record, the refused tool when exactly one registered tool was refused, else null (see `denied`) |
| `caller` | string | Token ID in HTTP mode, `stdio` otherwise; `unauthenticated` on a `rate_limited` or `unauthorized` record for requests without a valid token |
| `outcome` | string | `ok`, `refused` (blocked before the database), `error` (raised), `cancelled` (the caller gave up first: a client timeout or an MCP cancel; the statement is stopped and nothing is returned), `pool_timeout` (no pooled connection became free within `PG_MCP_POOL_ACQUIRE_TIMEOUT_S`; the SQL never ran and the agent gets a generic "server is busy" error), `rate_limited` (HTTP only: the request got `429` before any tool ran; see `rejected`), `unauthorized` (HTTP only: `401`, no valid bearer token; one record per request, which the per-address rate limit bounds; the body is not read before authentication, so no tool is named) or `forbidden` (HTTP only: `403`, a `tools/call` for a tool outside the token's list; nothing ran; see `denied`) |
| `sql` | string or null | The SQL with every literal replaced by `?` and comments removed; null when it could not be parsed |
| `sql_sha256` | string or null | sha256 of the original SQL text, hex |
| `sql_unparsed` | bool | true when sqlglot could not parse the SQL, so only the hash is stored |
| `param_count` | int | How many bound parameters were sent (never their values) |
| `rows` | int | Rows returned to the agent |
| `output_bytes` | int | UTF-8 size of the text returned to the agent |
| `duration_ms` | number | Wall time of the call inside the server |
| `sqlstate` | string | Only on database errors: the Postgres SQLSTATE code, e.g. `42501` |
| `prev` | string | Only with `PG_MCP_AUDIT_HMAC_KEY`: the `sig` of the record before this one (64 zeros for the first record of a chain) |
| `sig` | string | Only with `PG_MCP_AUDIT_HMAC_KEY`: HMAC-SHA256, hex, over every other field of this record (including `prev`) as sorted compact JSON |
| `rejected` | int | Only on `rate_limited`: how many `429`s this record covers. The first `429` for a caller is written at once; later ones are counted and written as one record with their count on the caller's next allowed request, by a sweep of all callers at most once a minute (for callers that went quiet), when a caller is dropped from the 10,000 tracked, or at shutdown. The sum of `rejected` is every `429` sent, unless the process is killed; a flood still adds at most about one record per caller per minute |
| `denied` | list of strings | Only on `forbidden`: the tool names the request was refused, sorted; a name the server does not register is written as `?`, so a client cannot put its own text in the file |
| `client` | string | Only on `rate_limited` and `unauthorized` for requests without a valid token: the TCP peer address (behind a proxy, the proxy's). `X-Forwarded-For` and `Forwarded` are ignored, so a client cannot choose this value |

For `query` the SQL is the agent's. For `inspect_schema` and `search_books` it is the SQL the server wrote; the table name, search term and filters are bound parameters and are not stored.

## Example

```json
{"ts":"2026-11-27T15:04:12.381+00:00","tool":"query","caller":"stdio","outcome":"ok","sql":"SELECT title FROM books WHERE isbn = ? AND title ILIKE $1","sql_sha256":"5b0c...e1","sql_unparsed":false,"param_count":1,"rows":1,"output_bytes":243,"duration_ms":3.71}
{"ts":"2026-11-27T15:04:20.006+00:00","tool":"query","caller":"analyst-laptop","outcome":"refused","sql":"SELECT ?; SELECT ?","sql_sha256":"9f2a...7c","sql_unparsed":false,"param_count":0,"rows":0,"output_bytes":64,"duration_ms":1.02}
{"ts":"2026-11-27T15:04:31.554+00:00","tool":"query","caller":"stdio","outcome":"error","sql":"SELECT * FROM staff_salaries","sql_sha256":"c41d...0b","sql_unparsed":false,"param_count":0,"rows":0,"output_bytes":201,"duration_ms":2.40,"sqlstate":"42501"}
{"ts":"2026-11-27T15:05:02.110+00:00","tool":null,"caller":"analyst-laptop","outcome":"rate_limited","sql":null,"sql_sha256":null,"sql_unparsed":false,"param_count":0,"rows":0,"output_bytes":0,"duration_ms":0.0,"rejected":1}
{"ts":"2026-11-27T15:05:09.415+00:00","tool":"query","caller":"catalog-bot","outcome":"forbidden","sql":null,"sql_sha256":null,"sql_unparsed":false,"param_count":0,"rows":0,"output_bytes":0,"duration_ms":0.0,"denied":["query"]}
{"ts":"2026-11-27T15:05:12.020+00:00","tool":null,"caller":"unauthenticated","outcome":"unauthorized","sql":null,"sql_sha256":null,"sql_unparsed":false,"param_count":0,"rows":0,"output_bytes":0,"duration_ms":0.0,"client":"127.0.0.1"}
```

## Rotation and signing

Code: `AuditLog.write`, `verify_main` in [`src/pg_mcp/audit.py`](../src/pg_mcp/audit.py). Tests: [`tests/test_audit_integrity.py`](../tests/test_audit_integrity.py).

Rotation. Before a record would take the file past `PG_MCP_AUDIT_MAX_BYTES` (default 10 MB, `0` = never), the file is renamed to `<path>.1`, the older copies move up one number, and the copy past `PG_MCP_AUDIT_BACKUPS` (default 10) is dropped. A record larger than the limit goes alone into a fresh file. The live file is renamed first (to `<path>.rotating`), so if any rename fails the record is not written, the result is withheld as for any failed write, and no copy is dropped: copies move up only as far as the first free number, so a retry fills the gap a failed attempt left instead of shifting again. A `<path>.rotating` left by a crash is moved into place by the next rotation, and the verify command reads it in order.

Signing. With `PG_MCP_AUDIT_HMAC_KEY` set (at least 32 characters after surrounding whitespace is stripped; for example `python -c "import secrets; print(secrets.token_hex(32))"`), each record gets `prev` and `sig`. The chain continues across rotation and restarts: a new process reads the last record of the file (or of `<path>.1`) and chains from it. Without the key, records are written unsigned exactly as before and startup logs one warning. A bad key or bad rotation setting stops startup.

Check a file and its rotated copies, oldest first:

```bash
PG_MCP_AUDIT_HMAC_KEY=... python -m pg_mcp.audit ./pg-mcp-audit.jsonl   # or: pg-mcp-audit-verify [PATH]
```

It prints one line per problem with `file:line`, or `OK` and the last record's `sig`, and exits `0` when every record is signed and the chain is intact, `1` when not, `2` on a usage error (no key, no file). Problems it reports:

| What was done to the file | What verify says |
|---|---|
| A field of a record changed | `signature does not match` on that line |
| A record deleted, inserted or moved | `chain broken` on the next record |
| A rotated file deleted from the middle | `chain broken` on the first record after the gap |
| An unsigned or unreadable line added, or a line with a duplicate key | `unsigned record` or `not a JSON record (or has duplicate keys)` |

What it cannot show: records cut from the end of the newest file (keep the last `sig` it prints somewhere else and compare), records cut from the start of the oldest file (that looks the same as rotation, so it is printed as a note, not a failure), or anything done by someone who holds the key. Use one key per chain; after changing it, old records verify only with the old key. Several processes may write one file: each write takes an exclusive `flock` on `<path>.lock` (created `0600`; a symlink there is refused) and chains from the last record on disk, so their records form one chain. The wait for the lock is bounded by `PG_MCP_AUDIT_LOCK_TIMEOUT_S` (default 2 s, at most 60); after that the write fails and the result is withheld, so a stuck holder cannot hang the server. Keep the audit directory private: anyone who can write there can hold the lock and make every call fail closed. Without `flock` (not Linux or macOS), use one writer per file.

## Redaction

Literal values are what carry data in agent SQL (`WHERE email = 'someone@example.com'`), so they are removed before anything is written:

1. sqlglot parses the SQL (postgres dialect) and every literal node is replaced by `?`: strings, numbers, booleans, dollar-quoted strings, `E''`, `U&''`, `N''`, bit and hex strings, and whole `INTERVAL '...'` values. `$1`-style placeholders are kept.
2. The SQL is rendered without comments, so text hidden in `/* ... */` or `-- ...` is dropped.
3. The rendered SQL is tokenized again. If any literal token is still present, nothing is stored except the hash (`sql: null`, `sql_unparsed: true`).

Never written: parameter values, tool arguments, result rows, Postgres error messages (they can quote row values), bearer tokens, and the body of a request refused with `401` or `403`.

## Limits

- `sql_sha256` is a plain hash. Someone holding the log can confirm a guess of the exact SQL text, including its literals, by hashing the guess. Treat the file as sensitive and keep the `0600` mode.
- Identifiers are kept (table and column names, aliases). An alias written as `SELECT 1 AS "secret"` is stored.
- Rotation drops the oldest copy, and the chain cannot show truncation at either end (see above); ship the files to your log system if you need longer retention or stronger tamper evidence.
