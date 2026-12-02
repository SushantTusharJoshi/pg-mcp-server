"""Audit file rotation by size and the HMAC chain that makes edits and deletions visible."""

import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
import time

import pytest

from pg_mcp import audit, server
from pg_mcp.audit import AuditLog, build_record
from tests import fakes

KEY_ENV = "PG_MCP_AUDIT_HMAC_KEY"


@pytest.fixture
def env(monkeypatch):
    for name in (KEY_ENV, "PG_MCP_AUDIT_MAX_BYTES", "PG_MCP_AUDIT_BACKUPS"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def key(env):
    value = secrets.token_hex(32)  # generated per run, never stored
    env.setenv(KEY_ENV, value)
    return value.encode()


def _record(i: int) -> dict:
    return build_record(tool="query", sql=f"SELECT {i}", param_count=0, rows=1, output_bytes=10,
                        duration_ms=1.5, outcome="ok", caller="stdio")


def _write(log: AuditLog, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        log.write(_record(i))


def _lines(path):
    return path.read_text().splitlines()


def _verify(path, key):
    return audit.verify_files(audit.audit_files(str(path)), key)


# -- rotation ------------------------------------------------------------------------------


def test_rotates_by_size_and_keeps_the_configured_count(env, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "2")
    path = tmp_path / "audit.jsonl"
    log = AuditLog(str(path))
    _write(log, 60)
    files = sorted(f for f in os.listdir(tmp_path) if not f.endswith(".lock"))  # the writers' lock file
    assert files == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2"]
    for name in files:
        st = os.stat(tmp_path / name)
        assert st.st_size <= 1024
        assert st.st_mode & 0o077 == 0
    # the newest records are kept, in order across the files, and the oldest were dropped
    kept = [json.loads(x)["sql"] for f in reversed(files) for x in _lines(tmp_path / f)]
    assert kept[-1] == "SELECT ?"
    assert len(kept) < 60


def test_no_rotation_with_max_bytes_zero(env, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "0")
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 200)
    assert sorted(os.listdir(tmp_path)) == ["audit.jsonl", "audit.jsonl.lock"]
    assert len(_lines(path)) == 200


def test_rotation_defaults(env):
    assert audit.rotation_settings() == (10_000_000, 10)


@pytest.mark.parametrize(("name", "value"), [
    ("PG_MCP_AUDIT_MAX_BYTES", "100"), ("PG_MCP_AUDIT_MAX_BYTES", "-1"), ("PG_MCP_AUDIT_MAX_BYTES", "10MB"),
    ("PG_MCP_AUDIT_BACKUPS", "0"), ("PG_MCP_AUDIT_BACKUPS", "1001"), ("PG_MCP_AUDIT_BACKUPS", "few"),
])
def test_bad_rotation_settings_stop_startup(env, name, value):
    env.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        audit.startup_check()


def test_bad_settings_at_write_time_withhold_the_result(env, monkeypatch):
    env.setenv("PG_MCP_AUDIT_BACKUPS", "0")
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
    assert asyncio.run(server.query("SELECT title FROM books")) == server.AUDIT_FAILED


def test_failed_rotation_withholds_the_result(env, monkeypatch, _audit_to_tmp):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    _audit_to_tmp.write_text("x" * 1020 + "\n")

    def refuse(*args):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(audit.os, "replace", refuse)
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
    assert asyncio.run(server.query("SELECT title FROM books")) == server.AUDIT_FAILED


# -- signing -------------------------------------------------------------------------------


def test_records_are_chained(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 5)
    recs = [json.loads(x) for x in _lines(path)]
    assert recs[0]["prev"] == audit.GENESIS
    assert all(b["prev"] == a["sig"] for a, b in zip(recs, recs[1:], strict=False))
    assert _verify(path, key) == (5, [], [])


def test_chain_continues_across_rotation(key, env, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "50")
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 40)
    assert len(audit.audit_files(str(path))) > 3
    assert _verify(path, key) == (40, [], [])


def test_chain_continues_across_a_restart(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 3)
    _write(AuditLog(str(path)), 3, start=3)  # a new process reads the chain head from the file
    assert _verify(path, key) == (6, [], [])


def test_dropped_oldest_files_are_a_note_not_a_failure(key, env, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "1")
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 40)
    count, problems, notes = _verify(path, key)
    assert problems == []
    assert len(notes) == 1 and "rotated away" in notes[0]


def test_an_edited_record_is_detected(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 5)
    lines = _lines(path)
    rec = json.loads(lines[2])
    rec["outcome"] = "refused"
    lines[2] = json.dumps(rec, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n")
    _, problems, _ = _verify(path, key)
    assert problems == [f"{path}:3: signature does not match (record edited, or signed with another key)"]


def test_a_deleted_record_is_detected(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 5)
    lines = _lines(path)
    del lines[2]
    path.write_text("\n".join(lines) + "\n")
    _, problems, _ = _verify(path, key)
    assert problems == [f"{path}:3: chain broken (a record before this one was deleted, inserted or moved)"]


def test_a_deleted_rotated_file_is_detected(key, env, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "50")
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 40)
    os.remove(f"{path}.2")
    _, problems, _ = _verify(path, key)
    assert len(problems) == 1 and "chain broken" in problems[0]


def test_reordered_records_are_detected(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 5)
    lines = _lines(path)
    lines[1], lines[2] = lines[2], lines[1]
    path.write_text("\n".join(lines) + "\n")
    _, problems, _ = _verify(path, key)
    assert problems and all("chain broken" in p for p in problems)


def test_a_forged_record_is_detected(key, tmp_path):
    """Without the key an inserted record cannot carry a valid signature."""
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 3)
    lines = _lines(path)
    forged = dict(json.loads(lines[1]), caller="someone-else")
    unsigned = {k: v for k, v in forged.items() if k not in ("prev", "sig")}
    lines.insert(2, json.dumps(forged))
    lines.insert(3, json.dumps(unsigned))
    path.write_text("\n".join(lines) + "\n")
    _, problems, _ = _verify(path, key)
    assert any(p.startswith(f"{path}:3: signature does not match") for p in problems)
    assert f"{path}:4: unsigned record" in problems


def test_another_key_does_not_verify(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 2)
    _, problems, _ = _verify(path, secrets.token_hex(32).encode())
    assert len(problems) == 2


def test_failed_write_does_not_advance_the_chain(key, tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(str(path))
    _write(log, 2)
    real_open = audit.os.open

    def failing_open(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(audit.os, "open", failing_open)
    with pytest.raises(OSError):
        log.write(_record(99))
    monkeypatch.setattr(audit.os, "open", real_open)
    _write(log, 2, start=2)
    assert _verify(path, key) == (4, [], [])


def test_short_key_stops_startup_and_withholds_results(env, monkeypatch):
    env.setenv(KEY_ENV, "too-short")
    with pytest.raises(ValueError, match="at least 32 characters"):
        audit.startup_check()
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
    assert asyncio.run(server.query("SELECT title FROM books")) == server.AUDIT_FAILED


def test_tool_records_are_signed_end_to_end(key, monkeypatch, _audit_to_tmp):
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
    asyncio.run(server.query("SELECT title FROM books"))
    asyncio.run(server.query("SELECT 1; SELECT 2"))
    assert _verify(_audit_to_tmp, key) == (2, [], [])
    assert key.decode() not in _audit_to_tmp.read_text()


# -- without a key -------------------------------------------------------------------------


def test_without_a_key_records_are_unsigned_and_verify_says_so(env, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 2)
    assert all("sig" not in json.loads(x) and "prev" not in json.loads(x) for x in _lines(path))
    _, problems, _ = _verify(path, secrets.token_hex(32).encode())
    assert problems == [f"{path}:1: unsigned record", f"{path}:2: unsigned record"]


def test_missing_key_warns_once_at_startup(env, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="pg_mcp")
    monkeypatch.setattr(server.mcp, "run", lambda transport: None)
    server.main()
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
    for _ in range(3):
        assert "Kindred" in asyncio.run(server.query("SELECT title FROM books"))
    warnings = [r for r in caplog.records if KEY_ENV in r.getMessage()]
    assert len(warnings) == 1


def test_no_warning_with_a_key(key, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="pg_mcp")
    monkeypatch.setattr(server.mcp, "run", lambda transport: None)
    server.main()
    assert not [r for r in caplog.records if KEY_ENV in r.getMessage()]


# -- the verify command --------------------------------------------------------------------


def _cli(path, key=None):
    env = {k: v for k, v in os.environ.items() if k != KEY_ENV}
    if key is not None:
        env[KEY_ENV] = key.decode()
    return subprocess.run([sys.executable, "-m", "pg_mcp.audit", str(path)], env=env, capture_output=True, text=True)


def test_verify_command_exit_codes(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 4)
    ok = _cli(path, key)
    assert ok.returncode == 0 and "OK: 4 signed record(s)" in ok.stdout
    assert f"last sig: {json.loads(_lines(path)[-1])['sig']}" in ok.stdout

    lines = _lines(path)
    del lines[1]
    path.write_text("\n".join(lines) + "\n")
    bad = _cli(path, key)
    assert bad.returncode == 1 and "chain broken" in bad.stdout and "FAILED" in bad.stdout

    assert _cli(path).returncode == 2  # no key
    assert _cli(tmp_path / "missing.jsonl", key).returncode == 2


# -- a failed rotation loses nothing -------------------------------------------------------


def _seed_rotated(tmp_path, backups):
    path = tmp_path / "audit.jsonl"
    path.write_text("live\n" + "x" * 1100 + "\n")
    for i in range(1, backups + 1):
        (tmp_path / f"audit.jsonl.{i}").write_text(f"backup {i}\n")
    return path


def _contents(tmp_path):
    return {p.name: p.read_text().splitlines()[0] for p in tmp_path.iterdir() if p.suffix != ".lock"}


def test_failed_live_rename_then_retry_drops_only_the_oldest(env, monkeypatch, tmp_path):
    """BACKUPS=3: a failed attempt followed by a good one must drop exactly one file, the oldest."""
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "3")
    path = _seed_rotated(tmp_path, 3)
    real_replace = audit.os.replace

    def live_rename_fails(src, dst):
        if str(src) == str(path):
            raise PermissionError("cannot rename the live file")
        return real_replace(src, dst)

    log = AuditLog(str(path))
    monkeypatch.setattr(audit.os, "replace", live_rename_fails)
    with pytest.raises(OSError):
        log.write(_record(1))
    monkeypatch.setattr(audit.os, "replace", real_replace)
    log.write(_record(2))
    values = _contents(tmp_path)
    assert sorted(values) == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2", "audit.jsonl.3"]
    assert [values[f"audit.jsonl.{i}"] for i in (1, 2, 3)] == ["live", "backup 1", "backup 2"]
    assert json.loads(values["audit.jsonl"])["sql"] == "SELECT ?"


def test_failed_live_rename_withholds_the_result_and_keeps_every_backup(env, monkeypatch, _audit_to_tmp):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "3")
    tmp_path = _audit_to_tmp.parent
    _seed_rotated(tmp_path, 3)
    real_replace = audit.os.replace

    def live_rename_fails(src, dst):
        if str(src) == str(_audit_to_tmp):
            raise PermissionError("cannot rename the live file")
        return real_replace(src, dst)

    monkeypatch.setattr(audit.os, "replace", live_rename_fails)
    fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
    for _ in range(3):  # retries must not shift the backups again
        assert asyncio.run(server.query("SELECT title FROM books")) == server.AUDIT_FAILED
    kept = sorted(v for k, v in _contents(tmp_path).items() if k != "audit.jsonl")
    assert kept == ["backup 1", "backup 2", "backup 3"]


def test_failed_shift_then_retry_loses_nothing(env, monkeypatch, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "3")
    path = _seed_rotated(tmp_path, 3)
    real_replace = audit.os.replace

    def second_shift_fails(src, dst):
        if str(src).endswith(".1"):
            raise PermissionError("cannot move .1")
        return real_replace(src, dst)

    log = AuditLog(str(path))
    monkeypatch.setattr(audit.os, "replace", second_shift_fails)
    with pytest.raises(OSError):
        log.write(_record(1))
    monkeypatch.setattr(audit.os, "replace", real_replace)
    log.write(_record(2))
    values = _contents(tmp_path)
    assert [values[f"audit.jsonl.{i}"] for i in (1, 2, 3)] == ["live", "backup 1", "backup 2"]


def test_half_finished_rotation_is_completed_and_verified_in_order(key, env, monkeypatch, tmp_path):
    """Live renamed, then both the copy moves and the put-back fail: nothing is lost and the chain holds."""
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "1024")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "3")
    path = tmp_path / "audit.jsonl"
    log = AuditLog(str(path))
    _write(log, 12)  # some rotated copies exist
    real_replace = audit.os.replace

    def only_live_rename_works(src, dst):
        if str(src) == str(path):
            return real_replace(src, dst)
        raise PermissionError("stuck")

    monkeypatch.setattr(audit.os, "replace", only_live_rename_works)
    with pytest.raises(OSError):
        _write(log, 20, start=12)
    assert (tmp_path / "audit.jsonl.rotating").exists()
    monkeypatch.setattr(audit.os, "replace", real_replace)
    count_before, problems, _ = _verify(path, key)
    assert problems == []  # verify reads path.rotating between .1 and the live file
    _write(log, 20, start=100)
    assert not (tmp_path / "audit.jsonl.rotating").exists()
    _, problems, _ = _verify(path, key)
    assert problems == []


# -- two writers on one file ---------------------------------------------------------------

WRITER = """
import sys
import time
from pg_mcp.audit import AuditLog, build_record
log = AuditLog(sys.argv[1])
for i in range(int(sys.argv[2])):
    log.write(build_record(tool="query", sql="SELECT 1", param_count=0, rows=1, output_bytes=1,
                           duration_ms=0.1, outcome="ok", caller=sys.argv[3]))
"""


def test_two_writers_in_turn_keep_one_chain(key, tmp_path):
    """Two servers on one file (e.g. HTTP and stdio sharing the default path) are not tampering."""
    path = tmp_path / "audit.jsonl"
    a, b = AuditLog(str(path)), AuditLog(str(path))
    for i in range(5):
        a.write(_record(i))
        b.write(_record(i))
    assert _verify(path, key) == (10, [], [])


def test_two_processes_writing_at_once_keep_one_chain(key, env, tmp_path):
    env.setenv("PG_MCP_AUDIT_MAX_BYTES", "4096")
    env.setenv("PG_MCP_AUDIT_BACKUPS", "1000")
    path = tmp_path / "audit.jsonl"
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(path), "300", f"writer-{n}"])
             for n in range(2)]
    assert [p.wait(60) for p in procs] == [0, 0]
    count, problems, notes = _verify(path, key)
    assert (count, problems, notes) == (600, [], [])


def test_lock_file_is_private(key, tmp_path):
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 1)
    assert os.stat(f"{path}.lock").st_mode & 0o077 == 0


# -- verify parsing and key hygiene --------------------------------------------------------


def test_duplicate_keys_are_rejected_by_verify(key, tmp_path):
    """A parser that keeps the first key and one that keeps the last would read different records;
    a line with a duplicate key verifies under one and lies under the other, so it is refused."""
    path = tmp_path / "audit.jsonl"
    _write(AuditLog(str(path)), 3)
    lines = _lines(path)
    lines[1] = lines[1].replace('{"ts":', '{"outcome":"refused","ts":', 1)  # last "outcome" still wins in json
    path.write_text("\n".join(lines) + "\n")
    _, problems, _ = _verify(path, key)
    assert problems == [f"{path}:2: not a JSON record (or has duplicate keys)",
                        f"{path}:3: chain broken (a record before this one was deleted, inserted or moved)"]


@pytest.mark.parametrize("value", [" " * 40, "\t\n " * 20, "  short-key-with-padding           "])
def test_whitespace_does_not_count_toward_the_key_length(env, value):
    env.setenv(KEY_ENV, value)
    with pytest.raises(ValueError, match="at least 32 characters"):
        audit.audit_key()


def test_surrounding_whitespace_is_stripped_from_the_key(env):
    value = secrets.token_hex(32)
    env.setenv(KEY_ENV, f"  {value}\n")
    assert audit.audit_key() == value.encode()


# -- a held lock never hangs the server ----------------------------------------------------

HOLDER = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
time.sleep(30)
"""


def test_held_audit_lock_withholds_the_result_instead_of_hanging(env, monkeypatch, _audit_to_tmp):
    """Another process holds <path>.lock: the call gives up after the lock timeout (default 2 s)."""
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, f"{_audit_to_tmp}.lock"],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        fakes.install(monkeypatch, server, fakes.Conn(rows=[{"title": "Kindred"}]))
        started = time.monotonic()
        out = asyncio.run(asyncio.wait_for(server.query("SELECT title FROM books"), timeout=10))
        elapsed = time.monotonic() - started
        assert out == server.AUDIT_FAILED
        assert 1.5 <= elapsed < 3.0
    finally:
        holder.kill()
        holder.wait()


def test_lock_timeout_setting(env, tmp_path):
    env.setenv("PG_MCP_AUDIT_LOCK_TIMEOUT_S", "0.2")
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path / "audit.jsonl.lock")],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        started = time.monotonic()
        with pytest.raises(OSError):
            AuditLog(str(tmp_path / "audit.jsonl")).write(_record(1))
        assert time.monotonic() - started < 1.0
    finally:
        holder.kill()
        holder.wait()


@pytest.mark.parametrize("value", ["0", "-1", "61", "soon", "nan", "inf"])
def test_bad_lock_timeout_stops_startup(env, value):
    env.setenv("PG_MCP_AUDIT_LOCK_TIMEOUT_S", value)
    with pytest.raises(ValueError, match="PG_MCP_AUDIT_LOCK_TIMEOUT_S"):
        audit.startup_check()


def test_lock_file_symlink_is_refused(env, tmp_path):
    """A planted symlink at <path>.lock must not make the server open (or create) another file."""
    target = tmp_path / "elsewhere"
    os.symlink(target, tmp_path / "audit.jsonl.lock")
    with pytest.raises(OSError):
        AuditLog(str(tmp_path / "audit.jsonl")).write(_record(1))
    assert not target.exists()
