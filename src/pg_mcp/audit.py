"""Append one JSON line per tool call. Format: docs/audit-log.md.

What is stored: the SQL with every literal replaced by ?, a sha256 of the
original SQL, counts, timing, outcome and caller. What is never stored:
parameter values, tool arguments, result rows, error messages, tokens.

The file is rotated by size (PG_MCP_AUDIT_MAX_BYTES, PG_MCP_AUDIT_BACKUPS).
With PG_MCP_AUDIT_HMAC_KEY set, every record carries `prev` (the previous
record's `sig`) and `sig` (HMAC-SHA256 over the record), a chain that
`python -m pg_mcp.audit` (also `pg-mcp-audit-verify`) checks.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
import types
from datetime import datetime, timezone

from pg_mcp.sql_guard import redact_sql

fcntl: types.ModuleType | None
try:
    import fcntl
except ImportError:  # not Unix: no cross-process lock, one writer per file
    fcntl = None

log = logging.getLogger("pg_mcp")

DEFAULT_PATH = "pg-mcp-audit.jsonl"

MAX_BYTES_DEFAULT = 10_000_000
MAX_BYTES_FLOOR = 1024
BACKUPS_DEFAULT = 10
BACKUPS_LIMIT = 1000
LOCK_TIMEOUT_DEFAULT_S = 2.0
LOCK_TIMEOUT_MAX_S = 60.0
LOCK_RETRY_S = 0.02
KEY_ENV = "PG_MCP_AUDIT_HMAC_KEY"
KEY_MIN_CHARS = 32
# `prev` of the first record of a chain
GENESIS = "0" * 64


def audit_path() -> str:
    return os.getenv("PG_MCP_AUDIT_LOG") or os.path.join(os.getcwd(), DEFAULT_PATH)


def rotation_settings() -> tuple[int, int]:
    """(max bytes per file, 0 = never rotate; rotated files kept). Bad values raise ValueError."""
    raw = (os.getenv("PG_MCP_AUDIT_MAX_BYTES") or "").strip()
    max_bytes = MAX_BYTES_DEFAULT
    if raw:
        if not re.fullmatch(r"[0-9]+", raw) or 0 < int(raw) < MAX_BYTES_FLOOR:
            raise ValueError(f"PG_MCP_AUDIT_MAX_BYTES must be 0 (no rotation) or a whole number of at least "
                             f"{MAX_BYTES_FLOOR}")
        max_bytes = int(raw)
    raw = (os.getenv("PG_MCP_AUDIT_BACKUPS") or "").strip()
    backups = BACKUPS_DEFAULT
    if raw:
        if not re.fullmatch(r"[0-9]+", raw) or not 1 <= int(raw) <= BACKUPS_LIMIT:
            raise ValueError(f"PG_MCP_AUDIT_BACKUPS must be a whole number from 1 to {BACKUPS_LIMIT}")
        backups = int(raw)
    return max_bytes, backups


def lock_timeout() -> float:
    """Seconds a write waits for <path>.lock before failing (the result is then withheld)."""
    raw = (os.getenv("PG_MCP_AUDIT_LOCK_TIMEOUT_S") or "").strip()
    if not raw:
        return LOCK_TIMEOUT_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and 0 < value <= LOCK_TIMEOUT_MAX_S):
        raise ValueError(f"PG_MCP_AUDIT_LOCK_TIMEOUT_S must be a number of seconds above 0 and at most "
                         f"{LOCK_TIMEOUT_MAX_S:g}")
    return value


def audit_key() -> bytes | None:
    """The HMAC key from PG_MCP_AUDIT_HMAC_KEY, None when unset. A short key raises ValueError.

    Surrounding whitespace (a trailing newline from a key file) is stripped before the length check,
    so a key of spaces is refused instead of counting as 32 characters.
    """
    raw = os.getenv(KEY_ENV) or ""
    if not raw:
        return None
    raw = raw.strip()
    if len(raw) < KEY_MIN_CHARS:
        raise ValueError(f"{KEY_ENV} must be at least {KEY_MIN_CHARS} characters (for example 32 random bytes as hex)")
    return raw.encode("utf-8")


def startup_check() -> None:
    """Called once by main(): bad audit settings stop startup; a missing key is a single warning."""
    rotation_settings()
    lock_timeout()
    if audit_key() is None:
        log.warning("%s is not set: audit records are written unsigned, without tamper evidence", KEY_ENV)


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _mac(key: bytes, record: dict) -> str:
    """HMAC-SHA256 over the record without `sig`, as sorted compact JSON."""
    payload = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def sign_record(record: dict, key: bytes, prev: str) -> dict:
    """A copy of the record with `prev` and `sig`; changing, removing or reordering records breaks the chain."""
    signed = dict(record, prev=prev)
    signed["sig"] = _mac(key, signed)
    return signed


def _last_line(path: str) -> bytes | None:
    """The last non-empty line of a file, read from the end; None if the file is missing or empty."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return None
    with f:
        f.seek(0, os.SEEK_END)
        pos, buf = f.tell(), b""
        while pos > 0:
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            stripped = buf.rstrip(b"\n")
            if b"\n" in stripped:
                return stripped.rsplit(b"\n", 1)[1]
        return buf.rstrip(b"\n") or None


def _last_sig_on_disk(path: str) -> str:
    """Where a new process continues the chain: the last record of the file, or of the newest rotated one."""
    for candidate in (path, f"{path}.rotating", f"{path}.1"):
        line = _last_line(candidate)
        if line is None:
            continue
        try:
            sig = json.loads(line).get("sig")
        except (ValueError, AttributeError):
            sig = None
        # an unsigned or unreadable last record starts a new chain; verify reports the break
        return sig if isinstance(sig, str) and re.fullmatch(r"[0-9a-f]{64}", sig) else GENESIS
    return GENESIS


@contextlib.contextmanager
def _locked(path: str, timeout: float):
    """An exclusive flock on path.lock (created 0600) while one record is rotated and written.

    A separate lock file, because rotation renames the audit file itself. Writers in other
    processes wait here, so each one reads the chain head and appends without interleaving.
    The wait is bounded: after `timeout` seconds it raises OSError, so the caller withholds the
    result instead of the event loop (and every HTTP request) hanging on a stuck holder.
    O_NOFOLLOW refuses a symlink planted at path.lock.
    """
    if fcntl is None:
        yield
        return
    fd = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"audit lock busy for {timeout:g} s") from None
                time.sleep(LOCK_RETRY_S)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def _into_slot_1(path: str, src: str, backups: int) -> None:
    """Move src to path.1, moving path.1, path.2, ... up only as far as the first free number.

    path.N (the oldest) is dropped only when every number is taken. A failure part way leaves a
    free number behind, so a retry fills that gap instead of shifting, and dropping, again.
    """
    gap = next((i for i in range(1, backups + 1) if not os.path.exists(f"{path}.{i}")), backups)
    # with no free number, os.replace onto path.N drops the oldest kept file
    for i in range(gap - 1, 0, -1):
        os.replace(f"{path}.{i}", f"{path}.{i + 1}")
    os.replace(src, f"{path}.1")


def _rotate(path: str, incoming: int, max_bytes: int, backups: int) -> None:
    """Before a write that would take the file past max_bytes: path -> path.1, older copies up one.

    The live file is renamed first, to path.rotating, so a failed rename changes nothing. If moving
    the copies fails after that, the live file is put back. Either way the write fails and its
    result is withheld, and no copy is dropped by a rotation that did not complete (beyond the one
    a completed rotation drops anyway).
    """
    pending = f"{path}.rotating"
    if os.path.exists(pending):
        # an earlier rotation stopped half way (crash, or the put-back failed): finish it first
        _into_slot_1(path, pending, backups)
    try:
        size = os.stat(path).st_size
    except FileNotFoundError:
        return
    if size == 0 or size + incoming <= max_bytes:
        return
    os.replace(path, pending)
    try:
        _into_slot_1(path, pending, backups)
    except OSError:
        try:
            os.replace(pending, path)
        except OSError:
            pass  # left as path.rotating; the next rotation finishes it, and verify reads it in order
        raise


# -- audit writer ------------------------------------------------------------
# What it does: turns one finished tool call into one JSON line with no values in it.
# Catch it:     "How do you audit what an agent ran without logging the data it sent?"
# Card:         docs/cards/audit-writer.md
def build_record(
    *,
    tool: str | None,
    sql: str | None,
    param_count: int,
    rows: int,
    output_bytes: int,
    duration_ms: float,
    outcome: str,
    caller: str,
    sqlstate: str | None = None,
) -> dict:
    # STEP: who, what and when
    record: dict = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "tool": tool,
        "caller": caller,
        "outcome": outcome,
    }
    # DECISION: no SQL for this call -> nothing to redact
    if sql is None:
        record.update(sql=None, sql_sha256=None, sql_unparsed=False)
    else:
        # STEP: sqlglot replaces every literal with ?, drops comments; None if it cannot parse
        normalized = redact_sql(sql)
        record.update(
            sql=normalized,
            sql_sha256=hashlib.sha256(sql.encode("utf-8")).hexdigest(),
            sql_unparsed=normalized is None,
        )
    record.update(
        param_count=param_count,
        rows=rows,
        output_bytes=output_bytes,
        duration_ms=round(duration_ms, 2),
    )
    if sqlstate:
        record["sqlstate"] = sqlstate
    # RETURN: counts and codes only; the server withholds the result if write() fails
    return record


def build_rate_limited_record(*, caller: str, client: str | None, rejected: int) -> dict:
    """An HTTP request refused with 429 before any tool ran (rate limit, ratelimit.py).

    Same fields as a tool record, with no tool and no SQL. `rejected` is how many 429s
    this record covers for the caller (counts are batched, see ratelimit.py).
    `client` is the remote address, only for requests without a valid token.
    """
    record = build_record(tool=None, sql=None, param_count=0, rows=0, output_bytes=0,
                          duration_ms=0.0, outcome="rate_limited", caller=caller)
    if client is not None:
        record["client"] = client
    record["rejected"] = rejected
    return record


# a 403 lists the denied tool names; a name the server does not register is written as this,
# so client-chosen text never reaches the audit file
UNKNOWN_TOOL = "?"


def build_http_refused_record(*, outcome: str, caller: str, client: str | None = None,
                              denied: list[str] | None = None) -> dict:
    """An HTTP request refused with 401 (`unauthorized`) or 403 (`forbidden`) before any tool ran.

    Same fields as a tool record, with no SQL. A 403 carries `denied` (the refused tool names,
    unregistered ones as `?`) and `tool` when exactly one registered tool was refused. A 401 carries
    `client`, the TCP peer address. Never the token, the body or the arguments.
    """
    tool = denied[0] if denied and len(denied) == 1 and denied[0] != UNKNOWN_TOOL else None
    record = build_record(tool=tool, sql=None, param_count=0, rows=0, output_bytes=0,
                          duration_ms=0.0, outcome=outcome, caller=caller)
    if client is not None:
        record["client"] = client
    if denied is not None:
        record["denied"] = denied
    return record


class AuditLog:
    """Append-only JSONL file, created with mode 0600, rotated by size, HMAC-chained when a key is set.

    Several writers (threads or processes) may share a file: each write holds an exclusive flock and
    reads the chain head from disk under it, so all records form one chain.
    """

    def __init__(self, path: str | None = None):
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> str:
        return self._path or audit_path()

    def write(self, record: dict) -> None:
        """Raises OSError or ValueError (bad settings) when the record is not written; the caller withholds."""
        key = audit_key()
        max_bytes, backups = rotation_settings()
        timeout = lock_timeout()
        path = self.path
        with self._lock, _locked(path, timeout):
            # STEP: sign, chaining from the last record on disk, read under the lock, so another
            # writer's records and a failed write of ours never break the chain
            if key is not None:
                record = sign_record(record, key, _last_sig_on_disk(path))
            data = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            # STEP: rotate first if this line would take the file past the size limit
            if max_bytes:
                _rotate(path, len(data), max_bytes, backups)
            # STEP: one line, appended, file created 0600
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write(data)


# -- verify ------------------------------------------------------------------


def audit_files(path: str) -> list[str]:
    """The audit file and its rotated copies, oldest first: path.N, ..., path.1, (path.rotating), path."""
    rotated = [f for f in glob.glob(glob.escape(path) + ".*") if re.fullmatch(r"[0-9]+", f[len(path) + 1:])]
    rotated.sort(key=lambda f: int(f[len(path) + 1:]), reverse=True)
    # a rotation that stopped half way leaves the old live file as path.rotating, older than path
    pending = [f"{path}.rotating"] if os.path.exists(f"{path}.rotating") else []
    return rotated + pending + ([path] if os.path.exists(path) else [])


def verify_files(files: list[str], key: bytes) -> tuple[int, list[str], list[str]]:
    """(signed records checked, problems, notes). Problems: an edited record (signature), a deleted,
    inserted or reordered one (chain), an unsigned or unreadable line."""
    count, problems, notes = 0, [], []
    prev: str | None = None
    for name in files:
        with open(name, "rb") as f:
            for n, raw in enumerate(f, 1):
                where = f"{name}:{n}"
                try:
                    # duplicate keys: one parser would read the first value, json the last
                    record = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
                except ValueError:
                    record = None
                if not isinstance(record, dict):
                    problems.append(f"{where}: not a JSON record (or has duplicate keys)")
                    continue
                sig = record.pop("sig", None)
                if not isinstance(sig, str) or not isinstance(record.get("prev"), str):
                    problems.append(f"{where}: unsigned record")
                    continue
                if not hmac.compare_digest(_mac(key, record), sig):
                    problems.append(f"{where}: signature does not match (record edited, or signed with another key)")
                if prev is None:
                    if record["prev"] != GENESIS:
                        notes.append(f"{where}: the chain starts after records not in these files "
                                     "(rotated away, or deleted from the start)")
                elif record["prev"] != prev:
                    problems.append(f"{where}: chain broken (a record before this one was deleted, inserted or moved)")
                prev = sig
                count += 1
    return count, problems, notes


def verify_main(argv: list[str] | None = None) -> int:
    """pg-mcp-audit-verify [PATH]: check the HMAC chain of PATH (default PG_MCP_AUDIT_LOG) and its rotated copies.

    Exit 0 when every record is signed and the chain is intact, 1 when not, 2 on a usage error.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 1 or (args and args[0].startswith("-")):
        print("usage: pg-mcp-audit-verify [PATH]   (key from PG_MCP_AUDIT_HMAC_KEY)", file=sys.stderr)
        return 2
    try:
        key = audit_key()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if key is None:
        print(f"error: set {KEY_ENV} to the key the server signs with", file=sys.stderr)
        return 2
    path = args[0] if args else audit_path()
    files = audit_files(path)
    if not files:
        print(f"error: no audit file at {path}", file=sys.stderr)
        return 2
    count, problems, notes = verify_files(files, key)
    for line in notes + problems:
        print(line)
    if problems:
        print(f"FAILED: {len(problems)} problem(s) in {len(files)} file(s), {count} signed record(s) read")
        return 1
    print(f"OK: {count} signed record(s) in {len(files)} file(s), chain intact")
    # compare with a copy kept elsewhere to notice records cut from the end
    print(f"last sig: {_last_sig_on_disk(files[-1])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(verify_main())
