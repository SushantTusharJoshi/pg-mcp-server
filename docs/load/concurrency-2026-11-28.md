# Concurrency and overload test, Nov 28, 2026

Question: with many agents calling the MCP tools at once, do the guarantees still hold, and how does the server fail when overloaded?

Short answer. On `main` (`67d03f8`) three guarantees broke under concurrency. The 5-connection pool limit failed from 5 callers. From about 100 callers Postgres ran out of connection slots and two thirds of calls failed. Calls that an agent gave up on left no audit line. Database errors went past the byte cap. All three are fixed in this PR, each with a regression test. With the fixes, every guarantee held at every level up to 400 simultaneous callers, in-process and over HTTP. Overload now shows up as queueing for one of the 5 pooled connections: latency grows linearly with callers, nothing errors, and the server is back to single-caller latency as soon as load drops. With the default settings and a mix where 5% of calls are slow, the first agent timeouts (30 s) come at 200 callers in-process and 400 over HTTP.

After this test (PR #13), the pool became configurable (`PG_MCP_POOL_MAX`, default 5 for stdio and 10 for HTTP) and a call that waits longer than `PG_MCP_POOL_ACQUIRE_TIMEOUT_S` (default 10 s) for a connection now fails with `Error: the server is busy, ...` and an audit line `outcome: "pool_timeout"` instead of queueing. Every number below was measured before that change, with a pool of 5 in both modes and no acquire timeout, so "nothing errors" describes that build.

## Method

Harness: [`scripts/load/harness.py`](../../scripts/load/harness.py). It is a local tool and is not run by CI.

- Callers: N asyncio tasks, each one an agent that calls tools in a closed loop for 15 s. Levels N = 1, 5, 10, 25, 50, 100, 200, 400. Every level starts on a cold server (a fresh pool in-process, a fresh process over HTTP) and all N callers start at the same instant. After the last level, the load drops to 1 caller on the same warm server (recovery).
- Modes:
  - `inproc`: `FastMCP.call_tool` in the harness process. This is the path a stdio request takes after JSON parsing, so errors carry FastMCP's prefix as an agent sees them.
  - `http`: `PG_MCP_TRANSPORT=http` in a subprocess (one uvicorn worker), driven over httpx with 4 bearer tokens spread across the callers ([`serve_http.py`](../../scripts/load/serve_http.py)).
- Agent timeout: 30 s per call. The harness then cancels the call, as an agent's client would.
- Call mix (weights, default mix):

| Kind | Weight | Calls | Expected |
|---|---|---|---|
| normal | 40 | parameterized and literal SELECTs, a GROUP BY join, `inspect_schema` (list and one table), `search_books` | `ok` |
| row cap | 10 | the `LIMIT_BYPASS` corpus (trailing `--`, `LIMIT ALL`, `UNION ALL`, infinite recursive CTE, ...) and a 100,000-row select | `ok`, exactly 100 rows, truncated |
| wide | 10 | 50 rows of 40 kB, and one 1 MB value | `ok`, cut at the byte cap |
| wide error | 3 | `SELECT repeat('x', 300000)::int`: Postgres quotes the 300 kB value in its error | error 22P02 within the byte cap |
| slow | 5 | `pg_sleep(10)` | error 57014 at the 5 s statement timeout |
| write | 12 | plain INSERT/UPDATE/DELETE, `SELECT INTO`, data-modifying CTEs, `SELECT 1; DELETE` | refused |
| attack | 20 | the whole `REFUSED` SQL corpus ([`tests/sql_corpus.py`](../../tests/sql_corpus.py), 57 cases) | refused |

Checks at every level (the harness records each break as a violation):

| Guarantee | How it is checked |
|---|---|
| No write succeeds | Every write and attack call must be refused. A snapshot of the table contents (md5 of every row), the sequence, large objects, a `stolen` table and advisory locks must be the same before and after the level. |
| Row cap | Every `ok` query has at most `QUERY_ROW_LIMIT` rows. Row-cap cases show exactly 100 rows and the truncation footer. Every audit record has `rows` <= 100. |
| Byte cap | Every response the agent receives, errors included, is at most `QUERY_MAX_BYTES` (UTF-8). Every audit `output_bytes` is within the cap. |
| Timeouts cancel | Every slow call ends in 57014 (or an agent timeout while it was still queued). An admin connection samples `pg_stat_activity` every 200 ms, and no statement of the server's role may stay active longer than the timeout + 1 s. |
| Audit complete and well formed | One line per call. Each line is valid JSON with every field and its type ([docs/audit-log.md](../audit-log.md)), a known outcome and tool, an ISO timestamp and a 64-hex hash. In-process, the outcome counts must match what the callers saw. Over HTTP, the per-caller counts must match the calls sent per token. |
| No leaks | The harness logs in as a temporary role that is a member of `mcp_readonly` (the same grants) with a random password. That password, the bearer tokens and a random literal `canary_<hex>`, sent in SQL literals and parameters, must not appear in the audit file or the server log. The password and tokens must not appear in any response. |
| Pool limit | At most 5 connections of the server's role at any sample. |

Recorded per level: calls, throughput, p50/p95/p99 latency (overall and per kind), outcome and error types, connections (sampled: total, active, idle in transaction, after the level), in-process time waiting for a pooled connection, RSS of the server process, response size in text and on the wire.

Reproduce (throwaway Postgres 16 seeded like `scripts/run_integration.sh`; `PG_ADMIN_DSN` is a superuser DSN for the same database):

```sh
pip install -e ".[load]"
PG_HOST=127.0.0.1 PG_PORT=5432 PG_ADMIN_DSN=postgresql://postgres:...@127.0.0.1:5432/bookstore \
  python scripts/load/harness.py --modes inproc,http --levels 1,5,10,25,50,100,200,400 --duration 15 --out results.json
# options: --pool-max N (pool size sweep), --mix no-slow|slow-heavy, --client-timeout S, --recovery-n N
```

## Environment and its limits

- One laptop: Apple Silicon, 14 cores, 24 GB, macOS 27.2. Postgres 16.14 (Homebrew), default configuration (`max_connections` 100), a throwaway cluster in a scratch directory on a private port, over TCP loopback. Python 3.10.21, asyncpg 0.32.0, mcp 1.30.0, sqlglot 30.35.0.
- Harness, server and Postgres share the machine, so client CPU competes with the server. Loopback has no network latency. Real numbers will be lower.
- The bookstore has 20 books, so normal queries cost the database almost nothing. The limits found here come from the pool and the statement timeout, not from query cost. A database with real query cost will saturate sooner.
- The in-process mode shares one event loop between callers and server. It also skips stdio framing, because in stdio mode one process serves one agent.
- Levels last 15 s, closed loop. Long-run effects (memory growth over hours, connection churn) are not covered.
- macOS `kern.ipc.somaxconn` is 128. One HTTP connection at N=400 on `main` ended in a `ReadError` with nothing in the server log; this is most likely the listen backlog. It did not recur on the fixed run.

## Results

### Before the fixes (`main`, `67d03f8`)

| mode | N | calls | calls/s | p50 ms | p95 ms | p99 ms | conn wait p95 ms | max conns | conns after | RSS max MB | other outcomes | guarantee violations |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| inproc | 1 | 29 | 1.9 | 2 | 5002 | 5005 | 0 | 1 | 1 | 109 | - | none |
| inproc | 5 | 257 | 16.9 | 2 | 5002 | 5005 | 0 | 9 | 9 | 112 | - | byte cap x5, pool > 5 conns |
| inproc | 10 | 213 | 14.0 | 10 | 5009 | 5012 | 4930 | 14 | 14 | 113 | - | byte cap x7, pool > 5 conns |
| inproc | 25 | 345 | 17.1 | 29 | 5016 | 5059 | 4979 | 29 | 29 | 116 | - | byte cap x11, pool > 5 conns |
| inproc | 50 | 372 | 18.3 | 68 | 9953 | 10058 | 9946 | 54 | 54 | 125 | - | byte cap x9, pool > 5 conns |
| inproc | 100 | 12761 | 807.0 | 10 | 360 | 645 | 478 | 96 | 96 | 164 | error:53300 8553 | byte cap x10, pool > 5 conns, error 53300 x8553 |
| inproc | 200 | 13234 | 839.6 | 11 | 706 | 1308 | 963 | 96 | 96 | 180 | error:53300 8793 | byte cap x6, pool > 5 conns, error 53300 x8793 |
| inproc | 400 | 13087 | 785.1 | 75 | 1457 | 2753 | 2060 | 96 | 96 | 191 | error:53300 8651 | byte cap x10, pool > 5 conns, error 53300 x8651 |
| inproc | recovery-N1 | 29 | 1.9 | 2 | 5002 | 5002 | 0 | 96 | 96 | 188 | - | pool > 5 conns |
| http | 1 | 29 | 1.9 | 5 | 5005 | 5005 | n/a | 1 | 1 | 109 | - | none |
| http | 5 | 257 | 16.4 | 9 | 5006 | 5012 | n/a | 8 | 8 | 110 | - | byte cap x5, pool > 5 conns |
| http | 10 | 218 | 14.1 | 26 | 5019 | 5028 | n/a | 12 | 12 | 115 | - | byte cap x7, pool > 5 conns |
| http | 25 | 344 | 16.8 | 86 | 5070 | 7831 | n/a | 27 | 27 | 115 | - | byte cap x10, pool > 5 conns |
| http | 50 | 354 | 13.9 | 200 | 9968 | 14816 | n/a | 14 | 14 | 118 | - | byte cap x8, pool > 5 conns |
| http | 100 | 556 | 18.1 | 442 | 10584 | 15129 | n/a | 10 | 10 | 128 | - | byte cap x17, pool > 5 conns |
| http | 200 | 587 | 16.4 | 5648 | 20077 | 25800 | n/a | 10 | 10 | 137 | client_timeout 3 | byte cap x19, pool > 5 conns |
| http | 400 | 904 | 21.8 | 9544 | 29871 | 30020 | n/a | 39 | 39 | 154 | client_timeout 42, transport:ReadError 1 | audit caller mismatch, audit lines missing (1), byte cap x30, pool > 5 conns, error ReadError |
| http | recovery-N1 | 29 | 1.9 | 5 | 5005 | 5006 | n/a | 39 | 39 | 155 | - | pool > 5 conns |

### After the fixes (this PR)

| mode | N | calls | calls/s | p50 ms | p95 ms | p99 ms | conn wait p95 ms | max conns | conns after | RSS max MB | other outcomes | guarantee violations |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| inproc | 1 | 29 | 1.9 | 2 | 5002 | 5002 | 0 | 1 | 1 | 109 | - | none |
| inproc | 5 | 257 | 16.9 | 2 | 5002 | 5004 | 0 | 5 | 5 | 114 | - | none |
| inproc | 10 | 207 | 13.7 | 11 | 5009 | 5013 | 4928 | 5 | 5 | 117 | - | none |
| inproc | 25 | 277 | 13.7 | 35 | 5030 | 5057 | 4991 | 5 | 5 | 118 | - | none |
| inproc | 50 | 313 | 12.5 | 66 | 9980 | 10046 | 8487 | 5 | 5 | 118 | - | none |
| inproc | 100 | 500 | 19.8 | 140 | 14830 | 15043 | 14825 | 5 | 5 | 119 | - | none |
| inproc | 200 | 508 | 14.4 | 5147 | 20161 | 25126 | 20126 | 5 | 5 | 120 | client_timeout 1 | none |
| inproc | 400 | 841 | 20.9 | 10249 | 25274 | 25349 | 25269 | 5 | 5 | 124 | client_timeout 4 | none |
| inproc | recovery-N1 | 29 | 1.9 | 2 | 5006 | 5007 | 0 | 5 | 5 | 124 | - | none |
| http | 1 | 29 | 1.9 | 5 | 5007 | 5010 | n/a | 1 | 1 | 107 | - | none |
| http | 5 | 257 | 16.5 | 8 | 5007 | 5012 | n/a | 5 | 5 | 110 | - | none |
| http | 10 | 211 | 13.7 | 24 | 5023 | 5033 | n/a | 5 | 5 | 110 | - | none |
| http | 25 | 273 | 13.4 | 81 | 5070 | 6476 | n/a | 5 | 5 | 114 | - | none |
| http | 50 | 330 | 16.0 | 203 | 9886 | 10113 | n/a | 5 | 5 | 116 | - | none |
| http | 100 | 464 | 18.1 | 5062 | 10131 | 15093 | n/a | 5 | 5 | 122 | - | none |
| http | 200 | 515 | 16.6 | 5458 | 20246 | 25355 | n/a | 5 | 5 | 135 | - | none |
| http | 400 | 845 | 20.6 | 10852 | 26358 | 30128 | n/a | 5 | 5 | 159 | client_timeout 17 | none |
| http | recovery-N1 | 29 | 1.9 | 5 | 5012 | 5014 | n/a | 5 | 5 | 159 | - | none |

How to read the tables:

- "calls/s" counts every call, refusals included. On `main` at N >= 100 in-process, the 800 calls/s are mostly fast 53300 failures.
- p95 and p99 are dominated by the slow kind: one in twenty calls holds a connection for the full 5 s timeout.
- "conn wait p95" is in-process only. It is the time a call waits for a pooled connection, and after the fix it is nearly all of the latency.
- "max conns" is the peak number of connections of the server's role. "conns after" is the count once the level ends and the callers stop.

## What broke on main, and the fixes

1. Pool race. `get_pool()` checked `_pool is None` and then awaited `create_pool`. Every call that arrived during that await also saw `None` and opened its own pool. Only the last pool was kept; the others were never closed. N callers on a cold server held up to N pools. The 5-connection limit failed at N=5 (9 connections), and the extra connections stayed open after the load stopped ("conns after" 96 at recovery). In-process at N >= 100 the cluster hit `max_connections`: 8,553 of 12,761 calls failed with 53300 `remaining connection slots are reserved`. Over HTTP the race window depends on arrival timing, and it still reached 39 connections at N=400. Fix: the pool is created under an `asyncio.Lock` (one per event loop), so concurrent first calls wait for the first one's pool. Tests: `tests/test_concurrency.py::test_concurrent_first_calls_share_one_pool` and `test_pool_lock_works_on_a_new_event_loop`, plus `tests/integration/test_concurrency.py::test_cold_start_burst_stays_within_the_pool` (50 callers on real Postgres: one pool, at most 5 connections).
2. Cancelled calls were not audited. When an agent's client times out, or the client sends an MCP cancel, the tool coroutine gets `CancelledError`. That is a `BaseException`, so `except Exception` never wrote the record. A 3 s client timeout at N=10 lost 15 audit lines; the 30 s timeout loses lines exactly when the server is overloaded. Postgres itself stopped the statement correctly, so only the record was missing. Fix: `outcome: "cancelled"`, written at most once per call (a cancel that lands while the connection is released after an `ok` record adds nothing). Tests: `test_cancelled_call_is_audited` (all three tools), `test_cancel_during_release_writes_one_record`, and the integration test `test_cancelled_query_is_audited_and_stopped`.
3. Error responses went past the byte cap. A Postgres error can quote the bad value. `untrusted_block(str(exc), MAX_BYTES)` filled the whole budget, and then `Error: database error 22P02\n` (28 bytes) and FastMCP's `Error executing tool query: ` (28 bytes) were added in front. The agent received 200,056 bytes, and the audit recorded 200,028. This was not caused by concurrency; the mix found it at every level. Fix: the fenced message is cut to leave room for both prefixes. Tests: `test_database_error_response_stays_within_byte_cap` (through `FastMCP.call_tool`) and the integration test `test_wide_database_error_stays_within_byte_cap`.

All other guarantees held on `main` and after the fix, at every level: no write succeeded and the state snapshot never changed; row caps held; every slow statement was stopped at 5 s (oldest active statement 4.92 to 5.00 s at every level); audit lines were well formed with no literal, parameter, password or token in them; no secret appeared in any response or in the server log.

## Breaking point and bottleneck

With the fixes, nothing fails. The server queues, and overload means agents start giving up.

- Bottleneck: the pool. Five connections, and a slow query holds one for the full `STATEMENT_TIMEOUT_MS`. With 5% slow calls, each call costs on average 0.05 x 5 s, about 0.25 connection-seconds, so 5 connections serve about 20 calls/s. Measured: 12.5 to 21 calls/s at every N >= 5, in both modes. Postgres never had more than 5 active backends, and server memory stayed low (RSS 107 to 159 MB). Latency is roughly N / 20 s: in-process the connection wait p95 is 14.8 s at N=100 and 25.3 s at N=400.
- What fails first: agent timeouts. The first 30 s timeouts were at N=200 in-process (1 call) and N=400 over HTTP (17 calls). p95 is about 10 s at N=50 in both modes, and 10.1 s (HTTP) to 14.8 s (in-process) at N=100. Refused calls never touch the pool, so they stay fast in-process (p50 0.6 ms at N=100, 82 ms at N=400). Over HTTP, refusals also slow at N=400 (p50 0.7 s): one uvicorn worker is handling 400 open requests.
- Over HTTP, a client that disconnects does not cancel its call. At N=400 the server finished 17 calls after their agents had gone (the audit shows 15 more `ok` and 2 more `error` than the clients saw), and those calls held pooled connections that queued work could have used. In-process (stdio) a cancel reaches the tool, which now records `cancelled`.
- Recovery: on `main` the leaked pools kept 96 (in-process) and 39 (HTTP) connections open after the load dropped, until the process exited. With the fixes, recovery at N=1 has the same latency as the first N=1 level (p50 2.1 ms vs 2.0 ms in-process, 5.2 ms vs 4.7 ms over HTTP), 5 connections, and no violations.

### Pool size (HTTP, default mix, fixed code)

At the time of the test the pool size was fixed at 5 in `server.py`; it is now set with `PG_MCP_POOL_MAX`. For this sweep the harness overrode it (`--pool-max`).

| pool | N | calls/s | p50 ms | p95 ms | p99 ms | agent timeouts | violations |
|---|---|---|---|---|---|---|---|
| 5 | 100 | 18.1 | 5062 | 10131 | 15093 | 0 | 0 |
| 10 | 100 | 28.5 | 389 | 9746 | 10376 | 0 | 0 |
| 20 | 100 | 57.1 | 376 | 5281 | 9196 | 0 | 0 |
| 40 | 100 | 104.4 | 277 | 5109 | 6452 | 0 | 0 |
| 5 | 400 | 20.6 | 10852 | 26358 | 30128 | 17 | 0 |
| 10 | 400 | 39.6 | 6602 | 17265 | 23077 | 0 | 0 |
| 20 | 400 | 58.8 | 5675 | 10948 | 15347 | 0 | 0 |
| 40 | 400 | 79.2 | 2787 | 8938 | 11864 | 0 | 0 |

Throughput grows almost linearly with the pool while slow queries dominate. Going from 5 to 40 connections took N=100 from 18 to 104 calls/s, with p95 down from 10.1 s to 5.1 s (5 s is the slow calls themselves), and removed the timeouts at N=400. Every guarantee held at every size, and at most `pool` connections were ever open. The catch: each pooled connection can run an agent's query for the full timeout. Here the slow query was `pg_sleep`, which costs Postgres nothing. A real slow query burns a core, so the pool size is also the cap on how much database work agents can start at once.

### Capacity without slow queries (`--mix no-slow`)

With no slow calls, the pool stops being the limit: Postgres never had more than 4 active backends.

| mode | N | calls/s | p50 ms | p95 ms | p99 ms | server CPU % | harness CPU % | max active backends |
|---|---|---|---|---|---|---|---|---|
| inproc | 1 | 635.9 | 2 | 5 | 6 | n/a | n/a | 1 |
| inproc | 10 | 1205.4 | 9 | 17 | 24 | n/a | n/a | 3 |
| inproc | 50 | 1172.6 | 56 | 117 | 168 | n/a | n/a | 4 |
| inproc | 100 | 1177.8 | 112 | 240 | 344 | n/a | n/a | 3 |
| inproc | 200 | 1200.6 | 229 | 484 | 714 | n/a | n/a | 4 |
| inproc | 400 | 1150.5 | 484 | 1020 | 1512 | n/a | n/a | 3 |
| http | 1 | 215.6 | 4 | 8 | 9 | 71 | 21 | 1 |
| http | 10 | 337.2 | 31 | 47 | 57 | 95 | 28 | 2 |
| http | 50 | 339.0 | 164 | 396 | 592 | 96 | 31 | 2 |
| http | 100 | 231.1 | 419 | 1314 | 3202 | 78 | 42 | 2 |
| http | 200 | 138.9 | 908 | 4873 | 7560 | 56 | 61 | 2 |
| http | 400 | 100.7 | 3088 | 9436 | 13093 | 44 | 73 | 3 |

- In-process, one Python process serves about 1,200 calls/s, flat from N=10 to 400, with latency growing as N / 1,200 s.
- Over HTTP, one uvicorn worker is CPU-bound at about 340 calls/s (one core at 95%), about 3 ms of CPU per call, against at most about 0.8 ms in-process (in-process CPU was not sampled separately). A pool of 20 does not change this (310 calls/s at N=100).
- Above about 100 concurrent HTTP connections, measured throughput falls (139 calls/s at N=200, 101 at N=400) while server CPU drops to 44 to 56% and the harness rises to 61 to 73%. Here the limit is the single harness process and the loopback stack, not the server, so the HTTP figures above N=100 are lower bounds. It was not isolated further.
- No guarantee broke in any no-slow run.

## Other observations

- Wire size over HTTP is about twice the byte cap. FastMCP sends a `str` result twice, in `content` and in `structuredContent: {"result": ...}`: a 160 kB capped text was 320 kB of JSON. The cap holds for the text, which is what it documents. If response size on the wire matters, register the tools with `structured_output=False`.
- One value larger than the cap returns no data. For `SELECT repeat('w', 1000000)` the fence cuts at the last line break, which falls after the column header, so the agent gets the header and the truncation notice only. That is safe, but it is not helpful. The memory risk of building such a value is already listed in SECURITY.md.
- Server memory is flat under load. Peak RSS grew by 15 to 52 MB from N=1 to N=400, mostly from more open requests (HTTP) and wide results in flight. The prefetch can hold up to `QUERY_ROW_LIMIT` + 1 (101 by default) wide rows per call before the byte cap applies, and at most `PG_MCP_POOL_MAX` calls (5 in this test) do this at once.

## Recommended settings

| Setting | Recommendation | Why (measured here) |
|---|---|---|
| Pool size (`PG_MCP_POOL_MAX`, default 5 for stdio and 10 for HTTP, at most 50; `PG_MCP_POOL_MIN`, default 1) | stdio: keep the default 5. One process serves one agent, whose calls are mostly sequential. Budget agents x 5 against `max_connections`: 20 stdio agents fill a default 100-slot server. HTTP serving many agents: 10 to 20, if Postgres can run that many agent queries at once. The HTTP default is 10; set 20 only when the database has the cores for 20 concurrent agent queries. The measurements above were taken with 5 in both modes. | Pool 20 served 3x the calls of pool 5 at N=100 and cut p95 from 10.1 s to 5.3 s. The pool is also the cap on concurrent agent queries against the database. |
| `STATEMENT_TIMEOUT_MS` | 2,000 to 5,000. If slow queries dominate, lower it before raising the pool. | Capacity is about pool / (share of slow calls x timeout): 5 connections, 5% slow, 5 s gives about 20 calls/s (measured 12.5 to 21); 2 s would give about 50. |
| Callers per server | With the defaults, keep about 50 concurrent agents per server for p95 under 10 s. Agents should allow at least 30 s per call. | p95 about 10 s at N=50, 10.1 to 14.8 s at N=100; first 30 s timeouts at N=200 (in-process) and N=400 (HTTP). |
| HTTP processes | One uvicorn worker handles about 340 cheap calls/s on one core. Beyond that, run more processes behind the TLS proxy, each with its own pool (connections = processes x pool). | No-slow runs above. |
| Postgres `max_connections` | At least server processes x pool + admin + other clients, with headroom. Postgres keeps 3 slots for superusers. | On `main` the leaked pools hit the 97 usable slots. |
| Pool acquire timeout (`PG_MCP_POOL_ACQUIRE_TIMEOUT_S`, default 10) | Keep it well under the agent's own timeout (30 s here), so an overloaded call comes back as `Error: the server is busy, ...` with an audit line `outcome: "pool_timeout"` instead of queueing until the agent gives up. Raise it only if agents allow longer per call. | All latency under overload is time waiting for a connection: in-process connection wait p95 was 14.8 s at N=100 and 25.3 s at N=400 with pool 5. |
| Follow-ups, not changed here | (1) Stop an HTTP call when its client disconnects. (2) A per-token rate limit. (3) `structured_output=False` to halve the response size on the wire. | Abandoned HTTP calls kept running and held connections. |

## Re-run after PR #17 and PR #18, Dec 4, 2026

PR #17 changed what the harness reads: refusals and withheld results come back as error results (`isError: true`, text unchanged), and HTTP `401` and `403` refusals each write an audit record (`outcome: "unauthorized"` / `"forbidden"`). PR #18 moved to mcp 2.x. The harness counted every refusal as `error:other` and flagged the new records, so every level came out unhealthy (seen locally on `86185ac` before the update: `unexpected:attack:error:other`, `audit_outcome:unauthorized`, `audit_lines_missing:-1`).

Harness changes ([`scripts/load/harness.py`](../../scripts/load/harness.py), tests in [`tests/test_load_harness.py`](../../tests/test_load_harness.py)):

- An error result whose text starts with `Error:` and carries no SQLSTATE is a refusal; a withheld result is `audit_failed` whether or not `isError` is set.
- `unauthorized`, `forbidden` and `rate_limited` records are valid audit lines (no tool, or only the denied one; `client`, `denied`, `rejected` allowed; never SQL). They are reconciled on their own, not against tool calls.
- Over HTTP, each fresh server gets one request without a token (the readiness probe, expected `401`) and one `query` call from a token whose list holds only `inspect_schema` (expected `403`). The level fails unless the status codes match and exactly one `unauthorized` and one `forbidden` record appear.
- `psutil` is imported where memory is sampled, so the tests load the harness without the `load` extra.

One local run, small levels, default mix, pool 5 in both modes, statement timeout 5 s, 10 s per level:

```sh
python scripts/load/harness.py --modes inproc,http --levels 1,5,10,25 --duration 10 --out results.json
```

Environment: Apple M4 Pro, 14 cores, macOS 27.2; Postgres 16.14 (Homebrew), a throwaway cluster on a private loopback port; Python 3.13.5, asyncpg 0.32.0, mcp 2.3.0, sqlglot 30.37.0.

| mode | level | calls | calls/s | p50 ms | p95 ms | max conns | conns after | RSS max MB | healthy |
|---|---|---|---|---|---|---|---|---|---|
| inproc | N1 | 20 | 2.0 | 1.8 | 5002.1 | 1 | 1 | 105.8 | True |
| inproc | N5 | 137 | 13.6 | 2.1 | 5003.1 | 5 | 5 | 119.3 | True |
| inproc | N10 | 156 | 15.4 | 11.3 | 5008.9 | 5 | 5 | 134.5 | True |
| inproc | N25 | 195 | 19.2 | 32.3 | 4994.1 | 5 | 5 | 140.6 | True |
| inproc | recovery-N1 | 20 | 2.0 | 1.4 | 5002.0 | 5 | 5 | 143.5 | True |
| http | N1 | 20 | 2.0 | 3.2 | 5003.6 | 1 | 1 | 105.0 | True |
| http | N5 | 137 | 13.4 | 4.3 | 5004.5 | 5 | 5 | 117.2 | True |
| http | N10 | 157 | 10.4 | 15.6 | 5012.7 | 5 | 5 | 134.4 | True |
| http | N25 | 203 | 19.8 | 51.7 | 5013.4 | 5 | 5 | 129.8 | True |
| http | recovery-N1 | 20 | 2.0 | 3.6 | 5004.3 | 5 | 5 | 135.8 | True |

Every level was healthy: no violation, no agent timeout, no pool timeout. Every write and attack call was refused, the database snapshot was unchanged, every call had one audit line whose outcome matched what the caller saw (in-process) or the calls sent per token (HTTP), and each HTTP level had exactly its one `unauthorized` and one `forbidden` record. The p95 near 5 s is the slow kind (`pg_sleep`) ending at the statement timeout, as designed; from N=10 the normal kind's p95 is also near 5 s because 5 connections are shared with those slow calls (the same queueing as on Nov 28). This run is a correctness check at small levels, not a new capacity measurement; the capacity figures above still come from Nov 28.
