"""PG-N12: the load harness (scripts/load/harness.py) reads results the way the server returns them since PR #17.

PR #17 made refusals error results (isError true) and audits HTTP 401 and 403 refusals. The harness still
counted a refusal as "error:other" and flagged the new `unauthorized` and `forbidden` records, so every
level came out unhealthy. These tests pin the harness's reading of each outcome; the harness itself
needs Postgres and runs locally only.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from pg_mcp import server
from pg_mcp.audit import build_http_refused_record, build_record

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "load" / "harness.py"
_spec = importlib.util.spec_from_file_location("load_harness", _PATH)
harness = importlib.util.module_from_spec(_spec)
sys.modules["load_harness"] = harness  # dataclasses look their module up by name
_spec.loader.exec_module(harness)

LIMITS = {"row_limit": 100, "max_bytes": 50_000, "timeout_ms": 5000, "pool_max": 5}
TOOLS = {"query", "inspect_schema", "search_books"}


@pytest.mark.parametrize(
    ("text", "is_error", "outcome"),
    [
        # refusals are error results since PR #17, text unchanged
        ("Error: only SELECT queries are allowed. DDL/DML statements are blocked.", True, "refused"),
        ("Error: query refused: expected exactly one statement, found 2.", True, "refused"),
        ("Error: query refused: the SQL is nested too deeply to check.", True, "refused"),
        # a withheld result is an error result too, and still its own outcome
        (server.AUDIT_FAILED, True, "audit_failed"),
        (server.AUDIT_FAILED, False, "audit_failed"),
        # raised tool errors come with the SDK prefix
        ("Error executing tool query: Error: database error 57014\n<<< ...", True, "error:57014"),
        ("Error executing tool query: " + server.POOL_BUSY, True, "pool_timeout"),
        ("Error executing tool query", True, "error:other"),
        ('{"code": -32603, "message": "boom"}', True, "error:other"),
        # results
        ("<<< BEGIN UNTRUSTED DATABASE DATA id=1 >>>\nn\n1\n(1 row)", False, "ok"),
        # a server from before PR #17 sent refusals with isError false
        ("Error: query refused: INTO is not allowed inside a read.", False, "refused"),
    ],
)
def test_classify_reads_post_pr17_results(text, is_error, outcome):
    assert harness.classify(text, is_error) == outcome


def _line(record: dict) -> str:
    return json.dumps(record)


def _tool_record(outcome="refused"):
    return build_record(tool="query", sql="SELECT 1; SELECT 2", param_count=0, rows=0, output_bytes=10,
                        duration_ms=1.0, outcome=outcome, caller="agent-0")


def test_http_refusal_records_are_valid_audit_lines():
    lines = [
        _line(_tool_record()),
        _line(build_http_refused_record(outcome="unauthorized", caller="unauthenticated", client="127.0.0.1")),
        _line(build_http_refused_record(outcome="forbidden", caller="reader", denied=["query"])),
        _line(build_http_refused_record(outcome="forbidden", caller="reader", denied=["?"])),
    ]
    records, violations = harness.validate_audit(lines, LIMITS, TOOLS, ["secret-token"])
    assert violations == []
    assert [r["outcome"] for r in records] == ["refused", "unauthorized", "forbidden", "forbidden"]


def test_audit_checks_still_catch_bad_records():
    bad_tool = _tool_record()
    bad_tool["tool"] = None  # a tool call record must name its tool
    extra = _tool_record()
    extra["client"] = "127.0.0.1"  # only HTTP refusals carry client
    http_with_sql = build_http_refused_record(outcome="forbidden", caller="reader", denied=["query"])
    http_with_sql["sql"] = "SELECT ?"
    unknown = _tool_record(outcome="teleported")
    lines = [_line(r) for r in (bad_tool, extra, http_with_sql, unknown)] + ['{"leak": "secret-token"}']
    _, violations = harness.validate_audit(lines, LIMITS, TOOLS, ["secret-token"])
    assert "audit_field:tool" in violations
    assert "audit_tool:None" in violations
    assert "audit_extra_fields:['client']" in violations
    assert "audit_sql_on_http_refusal" in violations
    assert "audit_outcome:teleported" in violations
    assert "secret_or_literal_in_audit" in violations
