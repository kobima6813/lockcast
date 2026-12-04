"""Split a migration file into statements and classify them.

Splitting uses Postgres's own scanner (through pglast), so semicolons inside strings,
comments and dollar-quoted bodies are handled the way the server handles them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import pglast
from pglast import ast, parse_sql
from pglast.enums import TransactionStmtKind

# Markers used by popular migration runners to separate the "up" part from the "down" part.
_UP_MARKERS = [
    re.compile(r"^\s*--\s*\+goose\s+Up\b", re.I | re.M),
    re.compile(r"^\s*--\s*migrate:up\b", re.I | re.M),
    re.compile(r"^\s*--\s*\+migrate\s+Up\b", re.I | re.M),
]
_DOWN_MARKERS = [
    re.compile(r"^\s*--\s*\+goose\s+Down\b", re.I | re.M),
    re.compile(r"^\s*--\s*migrate:down\b", re.I | re.M),
    re.compile(r"^\s*--\s*\+migrate\s+Down\b", re.I | re.M),
]
_NO_TX_MARKERS = [
    re.compile(r"^[ \t]*--\s*\+goose\s+NO\s+TRANSACTION", re.I | re.M),
    re.compile(r"^[ \t]*--\s*migrate:up\s+transaction:false", re.I | re.M),
    re.compile(r"^[ \t]*--\s*\+migrate\s+Up\s+notransaction", re.I | re.M),
    re.compile(r"^[ \t]*--\s*lockcast:\s*no-transaction", re.I | re.M),
    re.compile(r"^[ \t]*--\s*atlas:txmode\s+none", re.I | re.M),
    re.compile(r"disable_ddl_transaction!", re.I),
]
_FILE_TX_MARKERS = [re.compile(r"^[ \t]*--\s*lockcast:\s*transaction", re.I | re.M)]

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


def extract_up(sql: str) -> str:
    """Return only the "up" section when the file carries goose/dbmate/sql-migrate markers."""
    start = None
    for rx in _UP_MARKERS:
        m = rx.search(sql)
        if m and (start is None or m.start() < start):
            start = m.start()
    if start is None:
        return sql
    end = len(sql)
    for rx in _DOWN_MARKERS:
        m = rx.search(sql, start)
        if m and m.start() < end:
            end = m.start()
    # keep line numbers stable: blank out what precedes and follows instead of cutting it
    head = re.sub(r"[^\n]", "", sql[:start])
    tail = re.sub(r"[^\n]", "", sql[end:])
    return head + sql[start:end] + tail


def declared_tx_mode(sql: str) -> str | None:
    """"none" / "file" when the file itself says how its runner wraps it, else None."""
    if any(rx.search(sql) for rx in _NO_TX_MARKERS):
        return "none"
    if any(rx.search(sql) for rx in _FILE_TX_MARKERS):
        return "file"
    return None


def _strip_psql_meta(sql: str) -> str:
    # psql backslash commands are not SQL; blank them, keeping line numbers
    out = []
    for ln in sql.split("\n"):
        out.append("" if ln.lstrip().startswith("\\") else ln)
    return "\n".join(out)


def _first_token_offset(text: str) -> int:
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace():
            i += 1
        elif text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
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


def split_statements(sql: str) -> list[Statement]:
    sql = _strip_psql_meta(extract_up(sql.lstrip("\ufeff")))   # a UTF-8 byte order mark is not SQL
    if "\x00" in sql:
        # the Postgres scanner is a C string reader: it would silently drop everything after the NUL byte
        at = sql.index("\x00")
        text = sql.strip().replace("\x00", "")
        return [Statement(index=1, sql=text, line=sql.count("\n", 0, at) + 1, kind="Unknown",
                          parse_error="the file contains a NUL byte (is it a binary file or UTF-16 text?)")]
    try:
        slices = pglast.split(sql, with_parser=False, only_slices=True)
    except Exception as exc:  # scanner error: unterminated string, dollar quote or comment
        # Postgres would reject the whole file, so hand it on as one statement that carries the error. Every caller
        # already reports a statement with parse_error as "fails" for that file, and the other files still get checked.
        text = sql.strip()
        msg = str(exc).split("\n")[0] or "unterminated quoted text"
        return [Statement(index=1, sql=text, line=1, kind="Unknown", parse_error=f"cannot split SQL: {msg}")] if text else []
    out: list[Statement] = []
    for sl in slices:
        raw = sql[sl]
        off = _first_token_offset(raw)
        text = raw[off:].strip()
        if not text:
            continue
        line = sql.count("\n", 0, sl.start + off) + 1
        st = Statement(index=len(out) + 1, sql=text, line=line, kind="Unknown")
        try:
            node = parse_sql(text)[0].stmt
            st.node = node
            st.kind = type(node).__name__
            if isinstance(node, ast.TransactionStmt):
                if node.kind in _TX_BEGIN:
                    st.tx = "begin"
                elif node.kind in _TX_END:
                    st.tx = "end"
            st.no_tx = _no_tx(node)
        except Exception as exc:
            st.parse_error = str(exc).split("\n")[0]
        out.append(st)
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
