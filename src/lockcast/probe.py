"""v8: work-equivalent read-only probes on the live, full-size table (opt-in: ``--probe-dsn``).

A twin forecast extrapolates a small copy. Near the budget line that extrapolation is the weakest link (timing noise at
the twin is multiplied by the size ratio). For the statements whose cost is dominated by reading the table, lockcast can
instead time, on production itself, a *read-only* query that does the same read/sort/validate work as the DDL:

* CREATE [UNIQUE] INDEX / ADD PRIMARY KEY / ADD UNIQUE  ->  ``SELECT keys FROM t [WHERE pred] ORDER BY keys``
  (sequential scan + sort, with maintenance_work_mem and the maintenance parallel workers, like an index build)
* ADD CHECK / VALIDATE CHECK                            ->  ``SELECT count(*) FROM t WHERE (expr) IS FALSE``
* SET NOT NULL                                          ->  ``SELECT count(*) FROM t WHERE c IS NULL``
* ADD FOREIGN KEY / VALIDATE FOREIGN KEY                ->  the referential-integrity anti-join Postgres runs

The probe runs in a READ ONLY transaction with ``lock_timeout`` and a ``statement_timeout`` cap ("decide, don't
measure": when the probe is still running at the cap, the statement is already over the budget). The forecast is
probe time x a per-class phase ratio (read part -> whole statement: index writing, WAL, constraint bookkeeping) fitted
on development data only (calib_v8.json, "probe" block). Nothing is written; only AccessShareLock is taken.
"""
from __future__ import annotations

import re
import time

from pglast import parse_sql
from pglast.stream import RawStream

_BTREE_OK = {None, "", "btree", "hash"}


def _dp(node) -> str:
    return RawStream()(node)


def _rel(rv) -> str:
    s = f'"{rv.schemaname}".' if getattr(rv, "schemaname", None) else ""
    return s + f'"{rv.relname}"'


def _index_keys(params) -> list[str] | None:
    keys = []
    for p in params or []:
        if p.expr is not None:
            k = "(" + _dp(p.expr) + ")"
        elif p.name:
            k = f'"{p.name}"'
        else:
            return None
        if p.collation:
            k += " COLLATE " + ".".join(f'"{c.sval}"' for c in p.collation)
        o = getattr(p.ordering, "name", str(p.ordering)) if p.ordering is not None else ""
        if "DESC" in o:
            k += " DESC"
        n = getattr(p.nulls_ordering, "name", str(p.nulls_ordering)) if p.nulls_ordering is not None else ""
        if "FIRST" in n:
            k += " NULLS FIRST"
        elif "LAST" in n:
            k += " NULLS LAST"
        keys.append(k)
    return keys or None


def _sort_query(rel: str, keys: list[str], where: str | None) -> str:
    cols = ", ".join(re.sub(r"\s+(DESC|NULLS (FIRST|LAST))\b.*$", "", k) for k in keys)
    w = f" WHERE {where}" if where else ""
    return f"SELECT {cols} FROM ONLY {rel}{w} ORDER BY {', '.join(keys)}"


def derive(sql: str, lookup=None) -> dict | None:
    """Return {"cls", "table", "query", "sort": bool} for a probe-able statement, else None.

    ``lookup(table, constraint)`` -> (contype, definition, conrelid_qualified, confrelid_qualified) resolves VALIDATE
    CONSTRAINT on production (read-only catalog query)."""
    try:
        tree = parse_sql(sql)
    except Exception:                        # noqa: BLE001
        return None
    if len(tree) != 1:
        return None
    st = tree[0].stmt
    kind = type(st).__name__
    if kind == "IndexStmt":
        if st.concurrent:                    # does not block writes; nothing to decide
            return None
        if (st.accessMethod or None) not in _BTREE_OK:
            return None
        keys = _index_keys(st.indexParams)
        if not keys:
            return None
        rel = _rel(st.relation)
        where = _dp(st.whereClause) if st.whereClause is not None else None
        return {"cls": "index_unique" if st.unique else "index", "table": rel, "query": _sort_query(rel, keys, where),
                "sort": True}
    if kind != "AlterTableStmt" or len(st.cmds or ()) != 1:
        return None
    rel = _rel(st.relation)
    cmd = st.cmds[0]
    sub = getattr(cmd.subtype, "name", str(cmd.subtype))
    if sub == "AT_SetNotNull":
        return {"cls": "not_null", "table": rel, "query": f'SELECT count(*) FROM ONLY {rel} WHERE "{cmd.name}" IS NULL',
                "sort": False}
    if sub == "AT_AddConstraint":
        c = cmd.def_
        ct = getattr(c.contype, "name", str(c.contype))
        if getattr(c, "skip_validation", False):
            return None
        if ct == "CONSTR_CHECK":
            return {"cls": "check", "table": rel, "query": f"SELECT count(*) FROM ONLY {rel} WHERE ({_dp(c.raw_expr)}) IS FALSE",
                    "sort": False}
        if ct in ("CONSTR_PRIMARY", "CONSTR_UNIQUE") and c.keys and not c.indexname:
            keys = [f'"{k.sval}"' for k in c.keys]
            return {"cls": "index_unique", "table": rel, "query": _sort_query(rel, keys, None), "sort": True}
        if ct == "CONSTR_FOREIGN":
            fk = [k.sval for k in c.fk_attrs or ()]
            pk = [k.sval for k in c.pk_attrs or ()] or None
            return _fk(rel, fk, _rel(c.pktable), pk, lookup)
        return None
    if sub == "AT_ValidateConstraint" and lookup is not None:
        got = lookup(rel, cmd.name)
        if not got:
            return None
        contype, defn, fk, pkrel, pk = got
        if contype == "c":
            expr = re.sub(r"^CHECK\s*", "", defn.strip(), flags=re.I)
            expr = re.sub(r"\s*NOT VALID\s*$", "", expr, flags=re.I)
            return {"cls": "check", "table": rel, "query": f"SELECT count(*) FROM ONLY {rel} WHERE ({expr}) IS FALSE",
                    "sort": False}
        if contype == "f":
            return _fk(rel, fk, pkrel, pk, None)
    return None


def derive_rw(sql: str) -> dict | None:
    """v9: probes for row-writing and table-rewriting statements.

    * UPDATE / DELETE (no FROM / USING / WITH)  ->  ``SELECT count(*) FROM ONLY t [AS a] WHERE cond`` : the exact number
      of rows production would lock (cls ``dml_rows``); the forecast is rescaled when the twin's projection is off.
    * statements that rewrite a table (ALTER TABLE, VACUUM FULL, CLUSTER; the twin says whether it rewrote)  ->
      ``SELECT count(x) FROM ONLY t x`` : a full read that forms every row (cls ``rewrite_scan``). A rewrite must at
      least read the whole table under its ACCESS EXCLUSIVE lock, so the probe time is a physical LOWER bound."""
    try:
        tree = parse_sql(sql)
    except Exception:                        # noqa: BLE001
        return None
    if len(tree) != 1:
        return None
    st = tree[0].stmt
    kind = type(st).__name__
    if kind in ("UpdateStmt", "DeleteStmt"):
        if getattr(st, "withClause", None) is not None or getattr(st, "fromClause", None) or getattr(st, "usingClause", None):
            return None
        rel = _rel(st.relation)
        al = f' AS "{st.relation.alias.aliasname}"' if getattr(st.relation, "alias", None) is not None else ""
        w = f" WHERE {_dp(st.whereClause)}" if st.whereClause is not None else ""
        return {"cls": "dml_rows", "table": rel, "query": f"SELECT count(*) FROM ONLY {rel}{al}{w}", "sort": False}
    rv = None
    if kind == "AlterTableStmt":
        rv = st.relation
    elif kind == "ClusterStmt":
        rv = st.relation
    elif kind == "VacuumStmt" and st.rels and len(st.rels) == 1:
        rv = st.rels[0].relation
    if rv is None:
        return None
    rel = _rel(rv)
    return {"cls": "rewrite_scan", "table": rel, "query": f"SELECT count(x) FROM ONLY {rel} x", "sort": False}


def _fk(rel, fk, pkrel, pk, lookup) -> dict | None:
    if not fk:
        return None
    if pk is None:
        if lookup is None:
            return None
        pk = lookup(pkrel, None)
        if not pk or len(pk) != len(fk):
            return None
    on = " AND ".join(f'p."{b}" = c."{a}"' for a, b in zip(fk, pk))
    nn = " AND ".join(f'c."{a}" IS NOT NULL' for a in fk)
    q = (f"SELECT count(*) FROM ONLY {rel} c LEFT OUTER JOIN ONLY {pkrel} p ON {on} "
         f'WHERE p."{pk[0]}" IS NULL AND {nn}')
    return {"cls": "fk", "table": rel, "query": q, "sort": False}


class Prober:
    """Read-only probes against production. One connection, opened lazily."""

    def __init__(self, dsn: str, cap_s: float = 10.0, lock_timeout_ms: int = 100, log=None):
        self.dsn, self.cap_s, self.lock_timeout_ms = dsn, cap_s, lock_timeout_ms
        self.log = log or (lambda *_: None)
        self._conn = None
        self.history: list[dict] = []

    def conn(self):
        if self._conn is None:
            from .pgconn import connect
            self._conn = connect(self.dsn, autocommit=True, app="lockcast-probe")
            self._conn.execute("SET default_transaction_read_only = on")
        return self._conn

    def lookup(self, rel: str, conname: str | None):
        c = self.conn()
        if conname is None:                  # primary key columns of a referenced table
            r = c.execute("SELECT array_agg(a.attname ORDER BY k.o) FROM pg_constraint x "
                          "CROSS JOIN LATERAL unnest(x.conkey) WITH ORDINALITY k(n, o) "
                          "JOIN pg_attribute a ON a.attrelid = x.conrelid AND a.attnum = k.n "
                          "WHERE x.conrelid = %s::regclass AND x.contype = 'p'", (rel,)).fetchone()
            return list(r[0]) if r and r[0] else None
        r = c.execute("SELECT x.contype::text, pg_get_constraintdef(x.oid), x.confrelid::regclass::text, "
                      "(SELECT array_agg(a.attname ORDER BY k.o) FROM unnest(x.conkey) WITH ORDINALITY k(n, o) "
                      " JOIN pg_attribute a ON a.attrelid = x.conrelid AND a.attnum = k.n), "
                      "(SELECT array_agg(a.attname ORDER BY k.o) FROM unnest(x.confkey) WITH ORDINALITY k(n, o) "
                      " JOIN pg_attribute a ON a.attrelid = x.confrelid AND a.attnum = k.n) "
                      "FROM pg_constraint x WHERE x.conrelid = %s::regclass AND x.conname = %s", (rel, conname)).fetchone()
        if not r:
            return None
        return r[0], r[1], list(r[3] or []), r[2], list(r[4] or [])

    def run(self, d: dict, cap_s: float | None = None) -> dict:
        """Time the probe. Returns {"seconds", "timed_out", "rows", "error"}."""
        cap = float(cap_s or self.cap_s)
        c = self.conn()
        out = {"cls": d["cls"], "table": d["table"], "query": d["query"], "cap_s": cap, "timed_out": False,
               "seconds": None, "result": None, "error": None}
        try:
            with c.transaction():
                c.execute("SET TRANSACTION READ ONLY")
                c.execute(f"SET LOCAL lock_timeout = '{int(self.lock_timeout_ms)}ms'")
                c.execute(f"SET LOCAL statement_timeout = '{int(cap * 1000)}ms'")
                c.execute("SET LOCAL jit = off")
                if d.get("sort"):
                    mwm = c.execute("SHOW maintenance_work_mem").fetchone()[0]
                    mpw = c.execute("SHOW max_parallel_maintenance_workers").fetchone()[0]
                    c.execute(f"SET LOCAL work_mem = '{mwm}'")
                    c.execute(f"SET LOCAL max_parallel_workers_per_gather = {int(mpw)}")
                    for k in ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"):
                        c.execute(f"SET LOCAL {k} = off")
                    q = "EXPLAIN (ANALYZE, TIMING OFF, COSTS OFF, SUMMARY ON, FORMAT JSON) " + d["query"]
                else:
                    q = d["query"]
                t0 = time.perf_counter()
                r = c.execute(q).fetchone()
                out["seconds"] = time.perf_counter() - t0
                if d.get("sort"):
                    out["result"] = (r[0][0] if isinstance(r[0], list) else {}).get("Plan", {}).get("Actual Rows")
                else:
                    out["result"] = r[0]
                c.execute("ROLLBACK") if False else None
        except Exception as exc:             # noqa: BLE001 - a probe never breaks a check
            msg = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            if "statement timeout" in msg:
                out["timed_out"], out["seconds"] = True, cap
            else:
                out["error"] = msg
        self.history.append(out)
        return out

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
