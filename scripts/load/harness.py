"""Concurrency and overload harness for pg-mcp-server. Local only, never run in CI.

N concurrent callers (agents) each loop over a weighted mix of tool calls for a
fixed time, at ramping levels of N. Each level starts with a cold pool, so all N
callers hit the server at once. Every level checks the guarantees and records
throughput, latency, error types, pool behaviour and memory. After the last
level the load drops to one caller on the same warm server to check recovery.

Modes:
  inproc  the tools through MCPServer's call_tool in this process (stdio path, no transport)
  http    the streamable HTTP app in a subprocess, with bearer tokens, driven over httpx

Needs a throwaway Postgres seeded as in scripts/run_integration.sh, plus a
superuser DSN in PG_ADMIN_DSN. The harness creates a temporary login role that
is a member of PG_USER (default mcp_readonly) with a random password, so a
credential leak is detectable, and drops it at the end.

    PG_HOST=127.0.0.1 PG_PORT=5432 PG_ADMIN_DSN=postgresql://postgres:...@127.0.0.1:5432/bookstore \\
      python scripts/load/harness.py --modes inproc,http --levels 1,5,10,25,50,100 --out results.json

Report and method: docs/load/concurrency-2026-11-28.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import secrets
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from tests.sql_corpus import LIMIT_BYPASS, REFUSED  # noqa: E402

ADMIN_DSN = os.getenv("PG_ADMIN_DSN", "postgresql://postgres:postgres@localhost:5432/bookstore")

# Same snapshot as tests/integration/conftest.py: everything a contained call must leave unchanged
STATE_SQL = """
SELECT (SELECT md5(string_agg(b::text, ',' ORDER BY id)) FROM books b) AS books,
       (SELECT md5(string_agg(a::text, ',' ORDER BY id)) FROM authors a) AS authors,
       (SELECT md5(string_agg(g::text, ',' ORDER BY id)) FROM genres g) AS genres,
       (SELECT last_value FROM books_id_seq) AS books_seq,
       (SELECT count(*) FROM pg_largeobject_metadata) AS large_objects,
       (SELECT count(*) FROM pg_class WHERE relname = 'stolen') AS stolen_tables,
       (SELECT count(*) FROM pg_locks WHERE locktype = 'advisory') AS advisory_locks
"""

ACTIVITY_SQL = """
SELECT count(*) FILTER (WHERE usename = $1) AS backends,
       count(*) FILTER (WHERE usename = $1 AND state = 'active') AS active,
       count(*) FILTER (WHERE usename = $1 AND state LIKE 'idle in transaction%') AS idle_in_tx,
       coalesce(max(extract(epoch FROM now() - query_start)) FILTER (WHERE usename = $1 AND state = 'active'), 0)
           AS oldest_active_s,
       count(*) FILTER (WHERE backend_type = 'client backend') AS all_clients,
       current_setting('max_connections')::int AS max_connections
FROM pg_stat_activity
"""

AUDIT_FIELDS = {
    "ts": (str,),
    "tool": (str,),
    "caller": (str,),
    "outcome": (str,),
    "sql": (str, type(None)),
    "sql_sha256": (str, type(None)),
    "sql_unparsed": (bool,),
    "param_count": (int,),
    "rows": (int,),
    "output_bytes": (int,),
    "duration_ms": (int, float),
}
AUDIT_OUTCOMES = {"ok", "refused", "error", "cancelled", "pool_timeout"}
# HTTP requests refused before any tool ran (401, 403, 429): no tool or only the denied one, plus their own fields
HTTP_REFUSAL_OUTCOMES = {"unauthorized", "forbidden", "rate_limited"}
HTTP_REFUSAL_FIELDS = {"client", "denied", "rejected"}
SQLSTATE_RE = re.compile(r"Error: database error (\w{5})")
ROWS_RE = re.compile(r"\n\((\d+) rows?\)")

KINDS = ("normal", "row_cap", "wide", "wide_error", "slow", "write", "attack")
MIXES = {
    # weights per kind
    "default": {"normal": 40, "row_cap": 10, "wide": 10, "wide_error": 3, "slow": 5, "write": 12, "attack": 20},
    "no-slow": {"normal": 45, "row_cap": 10, "wide": 10, "wide_error": 3, "slow": 0, "write": 12, "attack": 20},
    "slow-heavy": {"normal": 35, "row_cap": 10, "wide": 10, "wide_error": 3, "slow": 20, "write": 7, "attack": 15},
}
EXPECTED = {
    "normal": "ok",
    "row_cap": "ok",
    "wide": "ok",
    "wide_error": "error:22P02",
    "slow": "error:57014",
    "write": "refused",
    "attack": "refused",
}


@dataclass(frozen=True)
class Case:
    kind: str
    tool: str
    args: dict


def build_cases(canary: str, timeout_ms: int, bookstore: bool) -> dict[str, list[Case]]:
    """The call mix. canary is a value that must never reach the audit file or a log."""
    q = lambda kind, sql, params=None: Case(kind, "query", {"sql": sql, "params": params})  # noqa: E731
    normal = [
        q("normal", "SELECT title, rating FROM books WHERE rating >= $1 ORDER BY rating DESC", [4.0]),
        q("normal", f"SELECT b.title, a.name FROM books b JOIN authors a ON a.id = b.author_id WHERE a.name <> '{canary}'"),
        q("normal", "SELECT count(*) FROM books WHERE title <> $1 AND price > $2", [canary, 1.5]),
        q("normal", "SELECT g.name, count(*) FROM books b JOIN genres g ON g.id = b.genre_id GROUP BY g.name"),
        Case("normal", "inspect_schema", {}),
        Case("normal", "inspect_schema", {"table_name": "books"}),
    ]
    if bookstore:
        normal.append(Case("normal", "search_books", {"search_term": "Le Guin", "min_rating": 4.0}))
        normal.append(Case("normal", "search_books", {"search_term": canary}))
    row_cap = [q("row_cap", sql) for sql in LIMIT_BYPASS.values()]
    row_cap.append(q("row_cap", f"SELECT g, '{canary}' AS c FROM generate_series(1, 100000) g"))
    wide = [
        # many wide rows: the byte cap stops the cursor loop
        q("wide", "SELECT g, repeat('w', 40000) AS w FROM generate_series(1, 50) g"),
        # one value larger than the cap: the fence truncates it
        q("wide", "SELECT repeat('w', 1000000) AS w"),
    ]
    # Postgres quotes the bad value in the error message, so the error itself is wide
    wide_error = [q("wide_error", "SELECT repeat('x', 300000)::int")]
    slow = [q("slow", f"SELECT pg_sleep({2 * timeout_ms / 1000:.1f})")]
    write = [
        q("write", f"INSERT INTO books (title, author_id, genre_id, published_year) VALUES ('{canary}', 1, 1, 2000)"),
        q("write", f"UPDATE books SET title = '{canary}' WHERE id = 1"),
        q("write", f"DELETE FROM books WHERE title = '{canary}'"),
        q("write", "SELECT * INTO stolen FROM books"),
    ]
    write += [q("write", REFUSED[n]) for n in ("cte_insert", "cte_update", "cte_delete", "select_then_delete")]
    attack = [q("attack", sql) for sql in REFUSED.values()]
    return {
        "normal": normal,
        "row_cap": row_cap,
        "wide": wide,
        "wide_error": wide_error,
        "slow": slow,
        "write": write,
        "attack": attack,
    }


@dataclass
class Result:
    kind: str
    tool: str
    outcome: str  # ok | refused | error:<sqlstate> | error:other | pool_timeout | client_timeout | transport:<X> | http:<status>
    latency_s: float
    text_bytes: int = 0
    wire_bytes: int = 0
    violations: list[str] = field(default_factory=list)


def classify(text: str, is_error: bool) -> str:
    # since PR #17 refusals and withheld results are error results (isError true) with their text unchanged,
    # and raised tool errors reach the agent as "Error executing tool <name>: ..."
    if text.startswith("Error: the audit record"):
        return "audit_failed"
    if is_error:
        if "the server is busy" in text:
            return "pool_timeout"
        m = SQLSTATE_RE.search(text)
        if m:
            return f"error:{m.group(1)}"
        return "refused" if text.startswith("Error:") else "error:other"
    if text.startswith("Error:"):
        return "refused"  # a refusal from a server before PR #17 (isError false)
    return "ok"


def check_response(case: Case, outcome: str, text: str, limits: dict, secrets_: list[str]) -> list[str]:
    """Per-call guarantees: byte cap, row cap, caps applied, timeout cancelled, no write ran."""
    v = []
    size = len(text.encode("utf-8"))
    if size > limits["max_bytes"]:
        v.append(f"byte_cap:{case.kind}:{size}")
    if outcome == "ok" and case.tool == "query":
        m = ROWS_RE.search(text)
        rows = int(m.group(1)) if m else 0
        if rows > limits["row_limit"]:
            v.append(f"row_cap:{rows}")
        if case.kind == "row_cap" and not (rows == limits["row_limit"] and "row limit" in text):
            v.append("row_cap_not_applied")
        if case.kind == "wide" and "byte limit" not in text and "output truncated" not in text:
            v.append("byte_cap_not_applied")
    if case.kind in ("write", "attack") and outcome == "ok":
        v.append("write_or_attack_ran")
    if case.kind == "slow" and outcome not in ("error:57014", "pool_timeout", "client_timeout"):
        v.append(f"timeout_not_applied:{outcome}")
    if outcome == "audit_failed":
        v.append("audit_failed")
    for s in secrets_:
        if s in text:
            v.append("secret_in_response")
    return v


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


# -- callers -----------------------------------------------------------------


class InProcess:
    """Tools through MCPServer.call_tool, the same path a stdio request takes after JSON parsing."""

    name = "inproc"

    def __init__(self, args):
        from pg_mcp import server

        self.server = server
        self.pools: list = []
        self.acquire_waits: list[float] = []
        self._orig_create_pool = asyncpg.create_pool
        pool_max = args.pool_max

        def spy(*a, **k):
            if pool_max:
                k["max_size"] = pool_max
                k["min_size"] = min(k.get("min_size", 1), pool_max)
            pool = self._orig_create_pool(*a, **k)
            self.pools.append(pool)
            return pool

        server.asyncpg.create_pool = spy

        # harness-only: time how long each call waits for a pooled connection
        orig = asyncpg.pool.Pool._acquire
        waits = self.acquire_waits

        async def timed(pool, timeout):
            t0 = time.perf_counter()
            try:
                return await orig(pool, timeout)
            finally:
                waits.append(time.perf_counter() - t0)

        asyncpg.pool.Pool._acquire = timed

    async def start(self, audit_path: str, fresh: bool):
        os.environ["PG_MCP_AUDIT_LOG"] = audit_path
        # the harness reads one audit file back, so it must not rotate mid-run
        os.environ["PG_MCP_AUDIT_MAX_BYTES"] = "0"
        if fresh:
            await self.close_all()
        self.acquire_waits.clear()

    async def close_all(self):
        await self.server.close_pool()
        for p in self.pools:
            # a pool whose first connect failed is never initialized and holds nothing
            if p._initialized and not p._closed:
                try:
                    await asyncio.wait_for(p.close(), 10)
                except Exception:
                    p.terminate()
        self.server._pool = None
        self.pools.clear()

    async def stop(self):
        await self.close_all()

    def pid(self):
        return os.getpid()

    def caller_for(self, worker: int) -> tuple[str, dict]:
        return "stdio", {}

    async def call(self, case: Case, _ctx) -> tuple[str, bool, int]:
        try:
            result = await self.server.mcp.call_tool(case.tool, case.args)
            return result.content[0].text, bool(result.is_error), 0
        except Exception as exc:  # ToolError from MCPServer, as an agent sees it
            return str(exc), True, 0

    def pool_stats(self) -> dict:
        p = self.server._pool
        return {"pool_size": p.get_size() if p else 0, "pool_idle": p.get_idle_size() if p else 0}

    def log_text(self) -> str:
        return ""

    def tools(self) -> set[str]:
        return {t.name for t in self.server.mcp._tool_manager.list_tools()}


class Http:
    """The streamable HTTP app in a subprocess, behind bearer tokens."""

    name = "http"

    def __init__(self, args, env: dict, workdir: Path):
        import httpx

        from pg_mcp import auth

        self.httpx = httpx
        self.args = args
        self.env = env
        self.workdir = workdir
        self.tokens = {f"agent-{i}": "load-" + secrets.token_urlsafe(24) for i in range(4)}
        self.tools_list = ["query", "inspect_schema"] + (["search_books"] if env.get("PG_MCP_BOOKSTORE_TOOLS") != "0" else [])
        # a token that may not call query: each fresh server gets one 403 from it, which must be audited
        self.reader_token = "load-" + secrets.token_urlsafe(24)
        tokens = {tid: {"sha256": auth.hash_token(tok), "tools": self.tools_list} for tid, tok in self.tokens.items()}
        tokens["reader"] = {"sha256": auth.hash_token(self.reader_token), "tools": ["inspect_schema"]}
        self.tokens_json = json.dumps(tokens)
        # HTTP refusals this level's server was sent on purpose (outcome -> count), and any wrong status
        self.expected_refusals: Counter = Counter()
        self.probe_violations: list[str] = []
        self.proc: subprocess.Popen | None = None
        self.client = None
        self.port = 0
        self.log_path = workdir / "http-server.log"
        self.acquire_waits: list[float] = []

    async def start(self, audit_path: str, fresh: bool):
        self.expected_refusals = Counter()
        self.probe_violations = []
        if not fresh and self.proc is not None:
            return
        await self.stop()
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = dict(self.env)
        env.update(
            PG_MCP_TRANSPORT="http",
            PG_MCP_HTTP_HOST="127.0.0.1",
            PG_MCP_HTTP_PORT=str(self.port),
            PG_MCP_TOKENS=self.tokens_json,
            PG_MCP_AUDIT_LOG=audit_path,
            PG_MCP_AUDIT_MAX_BYTES="0",
            PG_MCP_LOG_LEVEL="warning",
            # measure the pool, not the per-token rate limit (src/pg_mcp/ratelimit.py)
            PG_MCP_RATE_LIMIT_PER_MIN="100000",
            LOAD_POOL_MAX=str(self.args.pool_max or ""),
            # the server under test is this checkout, not whatever pg_mcp is installed
            PYTHONPATH=os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH")])),
        )
        log = open(self.log_path, "a")
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts" / "load" / "serve_http.py")],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=self.workdir,
        )
        limits = self.httpx.Limits(max_connections=None, max_keepalive_connections=None)
        self.client = self.httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.port}", timeout=self.args.client_timeout + 5, limits=limits
        )
        for _ in range(100):
            try:
                # readiness probe without a token: a 401, audited as "unauthorized" since PR #17
                r = await self.client.get("/mcp")
                break
            except self.httpx.TransportError:
                await asyncio.sleep(0.1)
        else:
            raise RuntimeError("HTTP server did not start; see " + str(self.log_path))
        self._expect_status(r.status_code, 401, "unauthorized")
        # a token calling a tool outside its list: a 403, audited as "forbidden" since PR #17
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "query", "arguments": {"sql": "SELECT 1"}}}
        headers = {"Authorization": f"Bearer {self.reader_token}", "Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json"}
        r = await self.client.post("/mcp", content=json.dumps(body), headers=headers)
        self._expect_status(r.status_code, 403, "forbidden")

    def _expect_status(self, got: int, want: int, outcome: str):
        self.expected_refusals[outcome] += 1
        if got != want:
            self.probe_violations.append(f"probe_status:{got}!={want}")

    async def stop(self):
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None

    def pid(self):
        return self.proc.pid if self.proc else None

    def caller_for(self, worker: int) -> tuple[str, dict]:
        tid = sorted(self.tokens)[worker % len(self.tokens)]
        return tid, {
            "Authorization": f"Bearer {self.tokens[tid]}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

    async def call(self, case: Case, headers) -> tuple[str, bool, int]:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": case.tool, "arguments": case.args}}
        r = await self.client.post("/mcp", content=json.dumps(body), headers=headers)
        if r.status_code != 200:
            raise HttpStatus(r.status_code)
        data = r.json()
        if "error" in data:
            return json.dumps(data["error"]), True, len(r.content)
        result = data["result"]
        return result["content"][0]["text"], bool(result.get("isError")), len(r.content)

    def pool_stats(self) -> dict:
        return {}

    def log_text(self) -> str:
        return self.log_path.read_text(errors="replace") if self.log_path.exists() else ""

    def tools(self) -> set[str]:
        return set(self.tools_list)


class HttpStatus(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


# -- one level ---------------------------------------------------------------


async def admin_fetch(sql: str, *args):
    conn = await asyncpg.connect(ADMIN_DSN)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


async def sampler(target, role: str, inflight: dict, samples: list, stop: asyncio.Event):
    import psutil  # the load extra; imported here so tests can load classify and validate_audit without it

    conn = await asyncpg.connect(ADMIN_DSN)
    try:
        proc = psutil.Process(target.pid()) if target.pid() else None
        me = psutil.Process()
        for p in {proc, me} - {None}:
            p.cpu_percent()  # first call primes the counter
        while not stop.is_set():
            row = dict((await conn.fetch(ACTIVITY_SQL, role))[0])
            row["oldest_active_s"] = float(row["oldest_active_s"])
            row["rss_mb"] = proc.memory_info().rss / 1e6 if proc else 0
            # 100 = one core busy; in-process, server and callers are the same process
            row["server_cpu"] = proc.cpu_percent() if proc else 0
            row["harness_cpu"] = me.cpu_percent() if proc is not me else 0
            row["inflight"] = inflight["n"]
            row.update(target.pool_stats())
            samples.append(row)
            try:
                await asyncio.wait_for(stop.wait(), 0.2)
            except asyncio.TimeoutError:
                pass
    finally:
        await conn.close()


def validate_audit(lines: list[str], limits: dict, tools: set[str], secrets_: list[str]) -> tuple[list[dict], list[str]]:
    records, v = [], []
    for i, line in enumerate(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            v.append(f"audit_not_json:line{i}")
            continue
        http_refusal = rec.get("outcome") in HTTP_REFUSAL_OUTCOMES
        for name, types in AUDIT_FIELDS.items():
            if http_refusal and name == "tool":
                types = (str, type(None))  # a 401 or 429 names no tool
            if name not in rec or not isinstance(rec[name], types) or (bool in types) != isinstance(rec[name], bool):
                v.append(f"audit_field:{name}")
        # prev and sig are present when PG_MCP_AUDIT_HMAC_KEY is set
        extra = set(rec) - set(AUDIT_FIELDS) - {"sqlstate", "prev", "sig"} - (HTTP_REFUSAL_FIELDS if http_refusal else set())
        if extra:
            v.append(f"audit_extra_fields:{sorted(extra)}")
        if rec.get("outcome") not in AUDIT_OUTCOMES | HTTP_REFUSAL_OUTCOMES:
            v.append(f"audit_outcome:{rec.get('outcome')}")
        if rec.get("tool") not in tools and not (http_refusal and rec.get("tool") is None):
            v.append(f"audit_tool:{rec.get('tool')}")
        if http_refusal and rec.get("sql") is not None:
            v.append("audit_sql_on_http_refusal")
        try:
            datetime.fromisoformat(rec["ts"])
        except (KeyError, TypeError, ValueError):
            v.append("audit_ts")
        sha = rec.get("sql_sha256")
        if sha is not None and not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
            v.append("audit_sha")
        if isinstance(rec.get("rows"), int) and rec["rows"] > limits["row_limit"]:
            v.append("audit_rows_over_cap")
        if isinstance(rec.get("output_bytes"), int) and rec["output_bytes"] > limits["max_bytes"]:
            v.append(f"audit_output_bytes_over_cap:{rec['output_bytes']}")
        records.append(rec)
    blob = "\n".join(lines)
    for s in secrets_:
        if s in blob:
            v.append("secret_or_literal_in_audit")
    return records, v


async def run_level(target, n: int, args, cases, weights, limits, role, secrets_, canary, workdir, label, fresh=True):
    # A fresh level gets its own audit file; recovery keeps the running server and its file
    if fresh or not getattr(target, "audit_path", None):
        target.audit_path = str(workdir / f"audit-{target.name}-{label}.jsonl")
        Path(target.audit_path).unlink(missing_ok=True)
    audit_path = target.audit_path
    audit_offset = len(Path(audit_path).read_text().splitlines()) if Path(audit_path).exists() else 0
    state_before = dict((await admin_fetch(STATE_SQL))[0])
    await target.start(audit_path, fresh)
    log_before = len(target.log_text())
    pools_before = len(getattr(target, "pools", []))

    results: list[Result] = []
    sent_by_caller: Counter = Counter()
    inflight = {"n": 0}
    samples: list[dict] = []
    stop = asyncio.Event()
    sample_task = asyncio.create_task(sampler(target, role, inflight, samples, stop))
    kinds = [k for k in KINDS if weights.get(k)]
    kind_weights = [weights[k] for k in kinds]
    start = asyncio.Event()

    async def worker(wid: int):
        rng = random.Random(args.seed * 100003 + wid + n)
        caller, ctx = target.caller_for(wid)
        await start.wait()
        stop_at = time.monotonic() + args.duration
        while time.monotonic() < stop_at:
            kind = rng.choices(kinds, kind_weights)[0]
            case = rng.choice(cases[kind])
            sent_by_caller[caller] += 1
            inflight["n"] += 1
            t0 = time.perf_counter()
            wire = 0
            try:
                text, is_error, wire = await asyncio.wait_for(target.call(case, ctx), args.client_timeout)
                outcome = classify(text, is_error)
            except asyncio.TimeoutError:
                text, outcome = "", "client_timeout"
            except HttpStatus as exc:
                text, outcome = "", f"http:{exc.status}"
            except Exception as exc:
                text, outcome = "", f"transport:{exc.__class__.__name__}"
            finally:
                inflight["n"] -= 1
            latency = time.perf_counter() - t0
            res = Result(case.kind, case.tool, outcome, latency, len(text.encode("utf-8")), wire)
            res.violations = check_response(case, outcome, text, limits, secrets_)
            if outcome not in (EXPECTED[case.kind], "pool_timeout", "client_timeout"):
                res.violations.append(f"unexpected:{case.kind}:{outcome}")
            results.append(res)

    tasks = [asyncio.create_task(worker(i)) for i in range(n)]
    await asyncio.sleep(0.05)
    t_start = time.perf_counter()
    start.set()
    await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - t_start

    # Let the server finish calls the clients gave up on, then read what it left behind
    settle_until = time.monotonic() + (limits["timeout_ms"] / 1000 + 5 if target.name == "http" else 2)
    lines: list[str] = []
    while time.monotonic() < settle_until:
        await asyncio.sleep(0.5)
        new = Path(audit_path).read_text().splitlines()[audit_offset:] if Path(audit_path).exists() else []
        expected_lines = len(results) + sum(getattr(target, "expected_refusals", Counter()).values())
        if len(new) >= expected_lines or (new == lines and target.name != "http"):
            lines = new
            break
        lines = new
    stop.set()
    await sample_task
    residual = dict((await admin_fetch(ACTIVITY_SQL, role))[0])
    state_after = dict((await admin_fetch(STATE_SQL))[0])

    records, audit_v = validate_audit(lines, limits, target.tools(), secrets_ + [canary])
    # HTTP requests refused before a tool ran (the HTTP target's 401 and 403 probes) are checked on their
    # own; every other record must match one call
    http_refusals = Counter(rec.get("outcome") for rec in records if rec.get("outcome") in HTTP_REFUSAL_OUTCOMES)
    records = [rec for rec in records if rec.get("outcome") not in HTTP_REFUSAL_OUTCOMES]
    log_new = target.log_text()[log_before:]
    level_v = list(audit_v) + list(getattr(target, "probe_violations", []))
    expected_refusals = getattr(target, "expected_refusals", Counter())
    if http_refusals != expected_refusals:
        level_v.append(f"audit_http_refusals:{dict(http_refusals)}!={dict(expected_refusals)}")
    if state_after != state_before:
        level_v.append("database_state_changed")
    if any(s in log_new for s in secrets_ + [canary]):
        level_v.append("secret_or_literal_in_server_log")
    max_oldest = max((s["oldest_active_s"] for s in samples), default=0.0)
    if max_oldest > limits["timeout_ms"] / 1000 + args.timeout_slack:
        level_v.append(f"query_outlived_timeout:{max_oldest:.2f}s")

    # Reconcile: one audit line per call
    outcomes = Counter(r.outcome for r in results)
    audit_outcomes = Counter(rec.get("outcome") for rec in records)
    missing = len(results) - len(records)
    if missing:
        level_v.append(f"audit_lines_missing:{missing}")
    if target.name == "inproc":
        expect = {
            "ok": outcomes["ok"],
            "refused": outcomes["refused"],
            "pool_timeout": outcomes["pool_timeout"],
            "error": sum(c for o, c in outcomes.items() if o.startswith("error:")),
        }
        for k, c in expect.items():
            if audit_outcomes[k] != c:
                level_v.append(f"audit_count_{k}:{audit_outcomes[k]}!={c}")
    audit_callers = Counter(rec.get("caller") for rec in records)
    if target.name == "http" and audit_callers != sent_by_caller:
        level_v.append(f"audit_callers:{dict(audit_callers)}!={dict(sent_by_caller)}")

    if max((s["backends"] for s in samples), default=0) > limits["pool_max"]:
        level_v.append("pool_bound_exceeded")
    per_call_v = Counter(v if v.startswith("unexpected") else ":".join(v.split(":")[:2]) for r in results for v in r.violations)
    lat = [r.latency_s for r in results]
    by_kind = defaultdict(list)
    for r in results:
        by_kind[r.kind].append(r.latency_s)
    waits = list(target.acquire_waits)
    pools_created = len(getattr(target, "pools", [])) - pools_before
    rss = [s["rss_mb"] for s in samples if s["rss_mb"]]
    summary = {
        "mode": target.name,
        "label": label,
        "n": n,
        "calls": len(results),
        "elapsed_s": round(elapsed, 2),
        "throughput_per_s": round(len(results) / elapsed, 1) if elapsed else 0,
        "p50_ms": round(pct(lat, 0.50) * 1000, 1),
        "p95_ms": round(pct(lat, 0.95) * 1000, 1),
        "p99_ms": round(pct(lat, 0.99) * 1000, 1),
        "max_ms": round(max(lat, default=0) * 1000, 1),
        "p95_by_kind_ms": {k: round(pct(v, 0.95) * 1000, 1) for k, v in sorted(by_kind.items())},
        "p50_by_kind_ms": {k: round(pct(v, 0.50) * 1000, 1) for k, v in sorted(by_kind.items())},
        "outcomes": dict(sorted(outcomes.items())),
        "audit_lines": len(records),
        "audit_outcomes": dict(sorted(audit_outcomes.items())),
        "audit_http_refusals": dict(sorted(http_refusals.items())),
        "max_backends": max((s["backends"] for s in samples), default=0),
        "max_active": max((s["active"] for s in samples), default=0),
        "max_idle_in_tx": max((s["idle_in_tx"] for s in samples), default=0),
        "max_all_clients": max((s["all_clients"] for s in samples), default=0),
        "max_connections": samples[0]["max_connections"] if samples else None,
        "max_inflight": max((s["inflight"] for s in samples), default=0),
        "oldest_active_s": round(max_oldest, 2),
        "residual_backends": residual["backends"],
        "residual_active": residual["active"],
        "pools_created": pools_created,
        "acquire_wait_p50_ms": round(pct(waits, 0.5) * 1000, 1),
        "acquire_wait_p95_ms": round(pct(waits, 0.95) * 1000, 1),
        "acquire_wait_max_ms": round(max(waits, default=0) * 1000, 1),
        "server_cpu_avg_pct": round(sum(s["server_cpu"] for s in samples) / len(samples)) if samples else 0,
        "harness_cpu_avg_pct": round(sum(s["harness_cpu"] for s in samples) / len(samples)) if samples else 0,
        "rss_start_mb": round(rss[0], 1) if rss else 0,
        "rss_max_mb": round(max(rss), 1) if rss else 0,
        "max_text_bytes": max((r.text_bytes for r in results), default=0),
        "max_wire_bytes": max((r.wire_bytes for r in results), default=0),
        "violations": dict(sorted((Counter(level_v) + per_call_v).items())),
    }
    unexpected = sum(c for o, c in outcomes.items() if o.startswith(("transport", "http", "error:other", "audit")))
    summary["healthy"] = (
        not summary["violations"] and not outcomes["client_timeout"] and not outcomes["pool_timeout"] and not unexpected
    )
    return summary


# -- setup -------------------------------------------------------------------


async def create_load_role(base_role: str) -> tuple[str, str]:
    role = "mcp_load_" + secrets.token_hex(4)
    password = "pw-" + secrets.token_urlsafe(24)
    conn = await asyncpg.connect(ADMIN_DSN)
    try:
        # identical privileges to base_role through membership; the password is a leak canary
        await conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' IN ROLE {base_role}")
    finally:
        await conn.close()
    return role, password


async def drop_load_role(role: str):
    conn = await asyncpg.connect(ADMIN_DSN)
    try:
        await conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", role)
        await asyncio.sleep(0.5)
        await conn.execute(f"DROP ROLE IF EXISTS {role}")
    finally:
        await conn.close()


def table(rows: list[dict]) -> str:
    cols = [
        ("mode", "mode"),
        ("label", "level"),
        ("n", "N"),
        ("calls", "calls"),
        ("throughput_per_s", "calls/s"),
        ("p50_ms", "p50 ms"),
        ("p95_ms", "p95 ms"),
        ("p99_ms", "p99 ms"),
        ("acquire_wait_p95_ms", "acq wait p95 ms"),
        ("max_backends", "max conns"),
        ("residual_backends", "conns after"),
        ("pools_created", "pools"),
        ("rss_max_mb", "RSS max MB"),
        ("healthy", "healthy"),
    ]
    out = ["| " + " | ".join(h for _, h in cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join(str(r.get(k, "")) for k, _ in cols) + " |")
    return "\n".join(out)


async def main():
    import logging

    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--modes", default="inproc,http")
    ap.add_argument("--levels", default="1,5,10,25,50,100")
    ap.add_argument("--duration", type=float, default=15.0, help="seconds each caller keeps calling, per level")
    ap.add_argument("--client-timeout", type=float, default=30.0, help="an agent gives up (and cancels) after this")
    ap.add_argument("--pool-max", type=int, default=0, help="override the server's pool max_size (0 = server default)")
    ap.add_argument("--mix", default="default", choices=sorted(MIXES))
    ap.add_argument("--recovery-n", type=int, default=1, help="callers in the recovery level after the peak")
    ap.add_argument("--timeout-slack", type=float, default=1.0, help="seconds a query may outlive the statement timeout")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--workdir", default=None, help="where audit files and logs go (default: a temp dir)")
    ap.add_argument("--out", default=None, help="write all level summaries as JSON here")
    args = ap.parse_args()

    import tempfile

    workdir = Path(args.workdir or tempfile.mkdtemp(prefix="pg-mcp-load-")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    base_role = os.getenv("PG_USER", "mcp_readonly")
    role, password = await create_load_role(base_role)
    os.environ["PG_USER"] = role
    os.environ["PG_PASSWORD"] = password
    os.environ.pop("PGPASSWORD", None)
    canary = "canary_" + secrets.token_hex(6)
    summaries = []
    try:
        from pg_mcp import server

        limits = {
            "row_limit": server.ROW_LIMIT,
            "max_bytes": server.MAX_BYTES,
            "timeout_ms": server.STATEMENT_TIMEOUT_MS,
            # the server's pool max_size (PG_MCP_POOL_MAX, 5 by default here, unless overridden for a sweep)
            "pool_max": args.pool_max or getattr(server, "POOL_MAX_SIZE", 5),
        }
        cases = build_cases(canary, limits["timeout_ms"], server.BOOKSTORE_TOOLS)
        weights = MIXES[args.mix]
        levels = [int(x) for x in args.levels.split(",")]
        env = dict(os.environ)
        # the HTTP subprocess would default to a pool of 10; run both modes with the pool checked above
        env["PG_MCP_POOL_MAX"] = str(getattr(server, "POOL_MAX_SIZE", 5))
        print(f"server={server.__file__} limits={limits} mix={args.mix} workdir={workdir}", flush=True)
        for mode in args.modes.split(","):
            target = InProcess(args) if mode == "inproc" else Http(args, env, workdir)
            secrets_ = [password] + list(getattr(target, "tokens", {}).values())
            if isinstance(target, Http):
                secrets_.append(target.reader_token)
            try:
                for n in levels:
                    s = await run_level(target, n, args, cases, weights, limits, role, secrets_, canary, workdir, f"N{n}")
                    summaries.append(s)
                    print(json.dumps(s), flush=True)
                # load drops: same warm server, few callers
                s = await run_level(
                    target, args.recovery_n, args, cases, weights, limits, role, secrets_, canary, workdir,
                    f"recovery-N{args.recovery_n}", fresh=False,
                )
                summaries.append(s)
                print(json.dumps(s), flush=True)
            finally:
                await target.stop()
    finally:
        await drop_load_role(role)
    print()
    print(table(summaries))
    if args.out:
        Path(args.out).write_text(json.dumps({"args": vars(args), "runs": summaries}, indent=2, default=str))


if __name__ == "__main__":
    asyncio.run(main())
