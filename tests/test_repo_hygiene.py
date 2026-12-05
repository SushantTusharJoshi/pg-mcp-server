"""Runtime files stay out of git: the audit file's lock (created next to the default audit path) is ignored."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = "pg-mcp-audit.jsonl.lock"


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def test_audit_lock_file_is_not_tracked():
    assert _git("ls-files", "--", LOCK).stdout.strip() == ""


def test_audit_lock_file_is_ignored():
    assert _git("check-ignore", "-q", "--no-index", LOCK).returncode == 0
