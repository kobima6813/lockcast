"""Write-aware index fill factor (v0.10.6, mechanism "WAFF").

PostgreSQL builds a B-tree at fillfactor 90 and a hash index at 75 unless told otherwise. The free space is
reserved for later inserts and key updates; on a table that is not written, it is never used and only makes the
index bigger. lockcast already watches the database (``profile --watch``) and parses the workload, so it knows,
per table, whether the index will be written. This module turns that into a build parameter:

* fillfactor = 100 when the table showed no more than ``max_writes_per_s`` written rows per second in the watch
  window AND no statement of the tuned workload writes a column the index stores (INSERT on the table, UPDATE that
  sets a key / INCLUDE / predicate column). DELETE does not split pages and is ignored.
* otherwise the PostgreSQL default is kept (the suggestion is unchanged).
* with no watch data at all, the rule needs ``assume_cold=True`` (an explicit caller decision); the default is
  to keep the PostgreSQL default.

Reads are not affected except that fewer pages are read. The decision is per index and reversible later with
``ALTER INDEX ... SET (fillfactor = ...)`` + REINDEX CONCURRENTLY.
"""
from __future__ import annotations

import re
import time

DEFAULT_FF = {"btree": 90, "hash": 75, "gist": 90, "spgist": 80}
PACKED_FF = 100


def written_columns(workload: list[str], table: str) -> tuple[bool, set]:
    """(table is inserted into, set of columns an UPDATE assigns) over the workload, by table name match."""
    short = table.split(".")[-1].strip('"').lower()
    tre = rf'(?:\b\w+\.)?"?{re.escape(short)}"?\b'
    ins, upd = False, set()
    for s in workload:
        if re.match(rf"\s*INSERT\s+INTO\s+{tre}", s, re.I):
            ins = True
        m = re.match(rf"\s*UPDATE\s+(?:ONLY\s+)?{tre}(?:\s+(?:AS\s+)?\w+)?\s+SET\s+(.*?)(?:\s+WHERE\s|\s+FROM\s|\s+RETURNING\s|$)",
                     s, re.I | re.S)
        if m:
            for part in re.split(r",(?![^()]*\))", m.group(1)):
                lhs = part.split("=")[0].strip().strip('"').lower()
                if lhs.startswith("("):
                    upd |= {x.strip().strip('"').lower() for x in lhs.strip("()").split(",")}
                elif lhs:
                    upd.add(lhs.split(".")[-1])
    return ins, upd


def _idents(expr: str) -> set:
    return {w.lower() for w in re.findall(r'"?([A-Za-z_][A-Za-z0-9_]*)"?', re.sub(r"'[^']*'", "", expr or ""))}


def decide(table: str, am: str, keys: list, include: list | None, where: str | None, workload: list[str],
           rows_written_per_s: float | None, max_writes_per_s: float = 0.0, assume_cold: bool = False) -> int | None:
    """Return 100 to build packed, or None to keep the PostgreSQL default. ``rows_written_per_s`` is the watched
    write rate of the table (None = not watched)."""
    am = (am or "btree").lower()
    if am not in DEFAULT_FF:
        return None
    if rows_written_per_s is None and not assume_cold:
        return None
    if rows_written_per_s is not None and rows_written_per_s > max_writes_per_s:
        return None
    ins, upd = written_columns(workload, table)
    if ins:
        return None
    stored = set()
    for e in list(keys) + list(include or []) + [where or ""]:
        stored |= _idents(e)
    if upd & stored:
        return None
    return PACKED_FF


def watched_rate(profile: dict, table: str) -> float | None:
    w = (profile or {}).get("watch") or {}
    t = (w.get("tables") or {}).get(table)
    if t is None:
        return 0.0 if w.get("tables") is not None and w.get("watch_seconds") else None
    return t.get("rows_written_per_s")


def sample_write_rates(conn, seconds: float = 10.0) -> dict:
    """Written rows per second per table over a short window (pg_stat_user_tables deltas; read-only)."""
    q = ("SELECT schemaname || '.' || relname, n_tup_ins + n_tup_upd + n_tup_del FROM pg_stat_user_tables")
    conn.execute("SELECT pg_stat_clear_snapshot()")
    a = dict(conn.execute(q).fetchall())
    t0 = time.time()
    time.sleep(seconds)
    conn.execute("SELECT pg_stat_clear_snapshot()")
    b = dict(conn.execute(q).fetchall())
    dt = max(time.time() - t0, 1e-6)
    return {k: round(max(b.get(k, 0) - a.get(k, 0), 0) / dt, 3) for k in b}


def with_clause(ddl: str, ff: int | None) -> str:
    """Insert WITH (fillfactor = ff) into a CREATE INDEX statement (before a top-level WHERE)."""
    if not ff:
        return ddl
    depth, q, i, S = 0, False, 0, ddl.upper()
    cut = len(ddl)
    while i < len(ddl):
        ch = ddl[i]
        if ch == "'":
            q = not q
        elif not q:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and S.startswith(" WHERE ", i):
                cut = i
                break
        i += 1
    return f"{ddl[:cut]} WITH (fillfactor = {ff}){ddl[cut:]}"
