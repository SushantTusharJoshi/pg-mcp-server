"""Parse agent SQL with sqlglot and refuse anything that is not one plain read.

This is one layer among several. The database (read-only transaction, a role
with SELECT on three tables, revoked functions, statement timeout) is the
boundary; this layer refuses early, before a connection is used, and gives the
agent a clear reason.
"""

from __future__ import annotations

import logging

import sqlglot
from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType

DIALECT = "postgres"

# sqlglot logs parser notes (for example "falling back to Command") that add noise, not signal
logging.getLogger("sqlglot").setLevel(logging.ERROR)

# Node types that write, change the schema, or are statements sqlglot could not
# model (it falls back to exp.Command for those, so refusing Command fails closed).
_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Copy,
    exp.Set,
    exp.Command,
    exp.Into,  # SELECT ... INTO new_table creates a table
    exp.Lock,  # SELECT ... FOR UPDATE / FOR SHARE takes row locks
)

# Functions with side effects, session state, dynamic SQL or file access.
# The database also stops most of these (read-only transaction, REVOKE,
# superuser-only defaults); refusing them here keeps the reason readable.
_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_notify",
        "set_config",
        "nextval",
        "setval",
        "loread",
        "lowrite",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_logical_emit_message",
        "txid_current",
        "pg_current_xact_id",
        # run a text argument as SQL, so a write keyword in that text would reach Postgres
        "ts_stat",
        "ts_rewrite",
        "crosstab",
        "crosstab2",
        "crosstab3",
        "crosstab4",
        "connectby",
    }
)
_FORBIDDEN_FUNCTION_PREFIXES = (
    "lo_",  # large objects: lo_create, lo_import, lo_export, lo_unlink, ...
    "dblink",  # opens connections to other databases
    "pg_advisory",  # session advisory locks outlive the transaction
    "pg_try_advisory",
    "query_to_xml",  # runs a SQL string the parser cannot see
    "cursor_to_xml",
)


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return node.sql_name().lower()


def _is_read(root: exp.Expr) -> bool:
    while isinstance(root, (exp.Subquery, exp.Paren)):
        root = root.this
    return isinstance(root, (exp.Select, exp.SetOperation))


# Fixed nesting caps, counted on tokens before anything is parsed (tests/test_deep_nesting.py).
# sqlglot parses recursively, so its own limit (a few dozen levels) moved with how deep the caller's stack
# already was; nested ARRAY[...] also takes about 2.3 times longer to parse per level (about 5 s at 18).
# Every measured single form parses at these caps with 200 spare stack frames (transports call this about
# 26 to 29 frames deep). The RecursionError catch below stays as a backstop for nesting without brackets.
MAX_NESTING = 16  # (, [ and { together ({ is not Postgres syntax, but sqlglot parses it recursively)
MAX_BRACKET_NESTING = 8  # [ alone; Postgres arrays have at most 6 dimensions
NESTED_TOO_DEEPLY = "the SQL is nested too deeply to check"

_OPEN = frozenset({TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.L_BRACE})
_CLOSE = frozenset({TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.R_BRACE})


def _too_deep(sql: str) -> bool:
    """True when brackets nest past either cap. Tokenizing is a loop, not recursion, so any depth is safe to
    count; brackets inside string literals and comments are not tokens and do not count. Raises TokenError
    for SQL the tokenizer rejects, which callers already treat as unparseable."""
    depth = brackets = 0
    open_brackets: list[bool] = []  # per open token: is it a [
    for tok in Postgres().tokenize(sql):
        if tok.token_type in _OPEN:
            is_bracket = tok.token_type == TokenType.L_BRACKET
            open_brackets.append(is_bracket)
            depth += 1
            brackets += is_bracket
            if depth > MAX_NESTING or brackets > MAX_BRACKET_NESTING:
                return True
        elif tok.token_type in _CLOSE and open_brackets:
            brackets -= open_brackets.pop()
            depth -= 1
    return False


def check_sql(sql: str) -> str | None:
    """Return None when the SQL is one plain read, else a short refusal reason."""
    try:
        if _too_deep(sql):
            return NESTED_TOO_DEEPLY
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except (ParseError, TokenError):
        return "the SQL could not be parsed as PostgreSQL"
    except RecursionError:
        # Backstop for deep nesting the caps do not count (CASE or NOT chains without brackets):
        # refusing keeps the call inside the normal refuse-and-audit path.
        return NESTED_TOO_DEEPLY

    if len(statements) != 1:
        return f"expected exactly one statement, found {len(statements)}"

    root = statements[0]
    if not _is_read(root):
        kind = "this statement type" if isinstance(root, exp.Command) else root.key.upper()
        return f"only SELECT or WITH ... SELECT is allowed, not {kind}"

    for node in root.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            return f"{node.key.upper()} is not allowed inside a read"
        if isinstance(node, exp.Func):
            name = _function_name(node)
            if name in _FORBIDDEN_FUNCTIONS or name.startswith(_FORBIDDEN_FUNCTION_PREFIXES):
                return f"function {name}() is not allowed"

    return None


# The sqlglot release the parser checks and the audit redaction were reviewed against; pyproject.toml pins
# exactly this version (test_sqlglot_is_the_reviewed_version), so an upgrade is a reviewed change.
SQLGLOT_REVIEWED_VERSION = "30.37.0"


# -- redaction for the audit log ---------------------------------------------

_LITERAL_NODES: tuple[type[exp.Expression], ...] = (
    exp.Literal,
    exp.Boolean,
    exp.RawString,  # $$dollar quoted$$
    exp.ByteString,  # E'escaped'
    exp.UnicodeString,
    exp.National,
    exp.BitString,
    exp.HexString,
)

_LITERAL_TOKENS = frozenset(
    {
        TokenType.STRING,
        TokenType.NUMBER,
        TokenType.HEREDOC_STRING,
        TokenType.BIT_STRING,
        TokenType.HEX_STRING,
        TokenType.BYTE_STRING,
        TokenType.NATIONAL_STRING,
        TokenType.RAW_STRING,
        TokenType.UNICODE_STRING,
    }
)

REDACTED = "?"


def _blank(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Interval):
        return exp.var(f"INTERVAL {REDACTED}")  # INTERVAL '1 day' carries its value in the unit too
    # $1 is a Parameter holding the literal 1; keep placeholders as they are
    if isinstance(node, _LITERAL_NODES) and not isinstance(node.parent, exp.Parameter):
        return exp.var(REDACTED)
    return node


def _has_literal_tokens(sql: str) -> bool:
    tokens = Postgres().tokenize(sql)
    for prev, tok in zip([None, *tokens], tokens, strict=False):
        if tok.token_type not in _LITERAL_TOKENS:
            continue
        if tok.token_type == TokenType.NUMBER and prev is not None and prev.token_type == TokenType.PARAMETER:
            continue  # the 1 in $1
        return True
    return False


def redact_sql(sql: str) -> str | None:
    """Return the SQL with every literal replaced by ? and comments dropped,
    or None when it cannot be parsed (the caller then stores only a hash)."""
    try:
        if _too_deep(sql):
            return None
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
        out = "; ".join(s.transform(_blank).sql(dialect=DIALECT, comments=False) for s in statements)
        # Belt and braces: if any literal token survived the rewrite, store nothing.
        if _has_literal_tokens(out):
            return None
    except (ParseError, TokenError, RecursionError):  # RecursionError: nested too deeply to parse
        return None
    return out
