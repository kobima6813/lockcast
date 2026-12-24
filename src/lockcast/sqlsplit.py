"""Split a migration file into statements and classify them.

Parse the complete SQL first. Only use lexical recovery for diagnostics if parsing
fails, since pglast's scanner-based splitter can silently drop unknown commands.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pglast
from pglast import ast, parse_sql
from pglast.enums import TransactionStmtKind

# Markers used by popular migration runners to separate the "up" part from the "down" part.
_UP_MARKERS = [
    re.compile(r"^[ \t]*--[ \t]*\+goose[ \t]+Up\b", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*migrate:up\b", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*\+migrate[ \t]+Up\b", re.I | re.M),
]
_DOWN_MARKERS = [
    re.compile(r"^[ \t]*--[ \t]*\+goose[ \t]+Down\b", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*migrate:down\b", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*\+migrate[ \t]+Down\b", re.I | re.M),
]
_NO_TX_MARKERS = [
    re.compile(r"^[ \t]*--[ \t]*\+goose[ \t]+NO\s+TRANSACTION", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*migrate:up\s+transaction:false", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*\+migrate[ \t]+Up\s+notransaction", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*lockcast:\s*no-transaction", re.I | re.M),
    re.compile(r"^[ \t]*--[ \t]*atlas:txmode\s+none", re.I | re.M),
    re.compile(r"disable_ddl_transaction!", re.I),
]
_FILE_TX_MARKERS = [re.compile(r"^[ \t]*--[ \t]*lockcast:\s*transaction", re.I | re.M)]

_TX_BEGIN = {TransactionStmtKind.TRANS_STMT_BEGIN, TransactionStmtKind.TRANS_STMT_START}
_TX_END = {
    TransactionStmtKind.TRANS_STMT_COMMIT,
    TransactionStmtKind.TRANS_STMT_ROLLBACK,
    TransactionStmtKind.TRANS_STMT_COMMIT_PREPARED,
    TransactionStmtKind.TRANS_STMT_ROLLBACK_PREPARED,
    TransactionStmtKind.TRANS_STMT_PREPARE,
}


@dataclass
class Statement:
    index: int                 # 1-based position in the file
    sql: str                   # statement text, no trailing semicolon
    line: int                  # 1-based line of the first token
    kind: str                  # AST node name, e.g. AlterTableStmt
    node: object = field(repr=False, default=None)
    tx: str = ""               # "begin" | "end" | "" (savepoints are passed through)
    no_tx: bool = False        # refuses to run inside a transaction block
    parse_error: str = ""

    @property
    def short(self) -> str:
        s = " ".join(self.sql.split())
        return s if len(s) <= 110 else s[:107] + "..."


_SPACE = " \t\v\f\r\n"
_LINE_BREAK = re.compile(r"\r\n?|\n")
# pg_dump's guard lines and a small set of inert migration boilerplate.
# Do not discard arbitrary psql directives (e.g. \i or \gexec).
_PSQL_META = re.compile(
    r"^([ \t]*\\)(?:(?:un)?restrict[ \t]+[A-Za-z0-9]+[ \t]*"
    r"|set[ \t]+ON_ERROR_STOP[ \t]+(?:on|true|1)[ \t]*"
    r"|echo(?:[ \t][\w .,:-]*)?)\r?$", re.M
)


def _directive_tokens(sql: str):
    # A pg_dump guard key may begin with a digit, e.g. 2abc is a scanner error.
    # Mask directive arguments at equal width. A backslash inside a literal or
    # comment will still belong to that token, never an ASCII_92 command token.
    masked = _PSQL_META.sub(lambda m: m.group(1).ljust(len(m.group())), sql)
    try:
        return pglast.scan(masked)
    except Exception:
        return []  # leave the SQL intact so normal parsing reports the error


def _comment_lines(sql: str) -> Iterator[tuple[int, str]]:
    """Only standalone SQL comments can be runner directives, never body text."""
    for t in _directive_tokens(sql):
        if t.name == "SQL_COMMENT":
            start = sql.rfind("\n", 0, t.start) + 1
            if not sql[start:t.start].strip(" \t"):
                yield start, sql[start:t.end + 1]


def extract_up(sql: str) -> str:
    """Honor one matching goose/dbmate/sql-migrate section, preserving line numbers."""
    if not any(rx.search(sql) for rx in _UP_MARKERS):
        return sql
    runner = None
    for start, line in _comment_lines(sql):
        if runner is None:
            runner = next((i for i, rx in enumerate(_UP_MARKERS) if rx.match(line)), None)
        elif _DOWN_MARKERS[runner].match(line):
            # Anything executable before Up is still checked. It must not disappear
            # just because a marker appears later in the file.
            return sql[:start] + "\n" * sql.count("\n", start)
    return sql


def declared_tx_mode(sql: str) -> str | None:
    """Read an explicit transaction mode from standalone migration comments."""
    if not any(rx.search(sql) for rx in _NO_TX_MARKERS + _FILE_TX_MARKERS):
        return None
    mode = None
    for _, line in _comment_lines(sql):
        if any(rx.search(line) for rx in _NO_TX_MARKERS):
            return "none"
        if any(rx.search(line) for rx in _FILE_TX_MARKERS):
            mode = "file"
    return mode


def _strip_psql_meta(sql: str) -> str:
    if not _PSQL_META.search(sql):
        return sql
    slashes = {t.start for t in _directive_tokens(sql) if t.name == "ASCII_92"}
    return _PSQL_META.sub(lambda m: "" if m.end(1) - 1 in slashes else m.group(), sql)


def _first_token_offset(text: str) -> int:
    # Older pglast releases include leading comments in RawStmt.stmt_location.
    # Only strip Postgres whitespace. Unicode spaces can be part of identifiers.
    i, n = 0, len(text)
    while i < n:
        if text[i] in _SPACE:
            i += 1
        elif text.startswith("--", i):
            br = _LINE_BREAK.search(text, i)
            i = br.end() if br else n
        elif text.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            break
    return i


_TXN_IN_BODY = re.compile(r"\b(COMMIT|ROLLBACK)\b", re.I)


def _no_tx(node) -> bool:
    if isinstance(node, ast.CallStmt):
        return True                      # a procedure may commit; inside a transaction block that fails
    if isinstance(node, ast.DoStmt):
        for a in node.args or ():
            if getattr(a, "defname", "") == "as":
                body = getattr(a.arg, "sval", "") or ""
                return bool(_TXN_IN_BODY.search(body))
        return False
    if isinstance(node, ast.IndexStmt):
        return bool(node.concurrent)
    if isinstance(node, ast.DropStmt):
        return bool(node.concurrent)
    if isinstance(node, ast.ReindexStmt):
        for p in node.params or ():
            if getattr(p, "defname", "") == "concurrently":
                return True
        return False
    if isinstance(node, ast.VacuumStmt):
        return bool(node.is_vacuumcmd)
    if isinstance(node, (ast.CreatedbStmt, ast.DropdbStmt, ast.AlterSystemStmt, ast.CreateTableSpaceStmt,
                         ast.DropTableSpaceStmt)):
        return True
    if isinstance(node, ast.ClusterStmt):
        return node.relation is None
    if isinstance(node, ast.AlterTableStmt):
        for c in node.cmds or ():
            d = getattr(c, "def_", None)
            if isinstance(d, ast.PartitionCmd) and getattr(d, "concurrent", False):
                return True
    return False


def _statement(index: int, line: int, text: str, node) -> Statement:
    st = Statement(index=index, sql=text, line=line, kind=type(node).__name__, node=node)
    if isinstance(node, ast.TransactionStmt):
        if node.kind in _TX_BEGIN:
            st.tx = "begin"
        elif node.kind in _TX_END:
            st.tx = "end"
    st.no_tx = _no_tx(node)
    return st


def _line_numbers(sql: str) -> Callable[[int], int]:
    # A schema dump can have thousands of statements. Index newlines once.
    starts = [m.end() for m in _LINE_BREAK.finditer(sql)]
    return lambda pos: 1 + bisect_right(starts, pos)


def _invalid(sql: str, exc: Exception) -> Statement:
    at = exc.args[1] if len(exc.args) > 1 and isinstance(exc.args[1], int) else 0
    msg = str(exc).split("\n")[0] or "SQL could not be parsed"
    return Statement(1, sql.strip(_SPACE), _line_numbers(sql)(at), "Unknown", parse_error=msg)


def _recover(sql: str, error: Exception) -> list[Statement]:
    """Retain malformed segments and neighboring statements for diagnostics.

    Use the scanner's actual semicolon tokens, not its guess at statement starts.
    A failed whole-input parse must never turn into an empty or successful file.
    """
    try:
        ends = [t.start for t in pglast.scan(sql) if t.name == "ASCII_59"]
    except Exception:  # unterminated string, comment, etc. No reliable boundaries.
        return [_invalid(sql, error)]
    out: list[Statement] = []
    line_at = _line_numbers(sql)
    start = 0
    for end in [*ends, len(sql)]:
        at = start + _first_token_offset(sql[start:end])
        text = sql[at:end].rstrip(_SPACE)
        start = end + 1
        if not text:
            continue
        index, line = len(out) + 1, line_at(at)
        try:
            (parsed,) = parse_sql(text)
            out.append(_statement(index, line, text, parsed.stmt))
        except Exception as exc:
            bad = _invalid(text, exc)
            bad.index, bad.line = index, line
            out.append(bad)
    return out if any(st.parse_error for st in out) else [_invalid(sql, error)]


def split_statements(sql: str, *, raw: bool = False) -> list[Statement]:
    """Parse migration SQL. Use raw=True for direct input without runner conventions."""
    if "\x00" in sql:
        # The Postgres scanner uses C strings and would lose everything after NUL.
        return [Statement(1, sql.replace("\x00", ""), _line_numbers(sql)(sql.index("\x00")), "Unknown",
                          parse_error="the file contains a NUL byte (is it a binary file or UTF-16 text?)")]
    if not raw:
        sql = _strip_psql_meta(extract_up(sql.lstrip("\ufeff")))
    try:
        parsed = parse_sql(sql)
    except Exception as exc:
        return _recover(sql, exc)
    out: list[Statement] = []
    line_at = _line_numbers(sql)
    for index, part in enumerate(parsed, 1):
        start = part.stmt_location or 0
        end = start + part.stmt_len if part.stmt_len else len(sql)
        start += _first_token_offset(sql[start:end])
        if start >= end or (end != len(sql) and sql[end:end + 1] != ";"):
            return [_invalid(sql, ValueError("inconsistent SQL statement boundaries"))]
        out.append(_statement(index, line_at(start), sql[start:end].rstrip(_SPACE), part.stmt))
    return out


def relation_name(rv) -> str:
    """schema-qualified, quoted name of a RangeVar as SQL text."""
    if rv is None:
        return ""
    parts = [p for p in (rv.schemaname, rv.relname) if p]
    return ".".join(quote_ident(p) for p in parts)


_IDENT_OK = re.compile(r"^[a-z_][a-z0-9_$]*$")
_RESERVED = {
    "all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric", "both", "case", "cast", "check",
    "collate", "column", "constraint", "create", "current_catalog", "current_date", "current_role", "current_time",
    "current_timestamp", "current_user", "default", "deferrable", "desc", "distinct", "do", "else", "end", "except",
    "false", "fetch", "for", "foreign", "from", "grant", "group", "having", "in", "initially", "intersect", "into",
    "lateral", "leading", "limit", "localtime", "localtimestamp", "not", "null", "offset", "on", "only", "or",
    "order", "placing", "primary", "references", "returning", "select", "session_user", "some", "symmetric",
    "table", "then", "to", "trailing", "true", "union", "unique", "user", "using", "variadic", "when", "where",
    "window", "with",
}


def quote_ident(name: str) -> str:
    if _IDENT_OK.match(name) and name not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
