"""v10: bounded-cost duplicate probe before UNIQUE index / constraint builds (read-only, opt-in with ``--probe-dsn``).

The twin generates rows that satisfy the keys a migration declares (intent.py), so a twin can never show that
production already holds duplicates of a new UNIQUE key; and duplicates that exist only in a few rows out of
millions would not be in a <=5% twin anyway. v10 decides it on production, read-only, with a bounded cost:

1. static proof  - an existing valid, non-partial, expression-free UNIQUE/PK index whose columns are a subset of the
                   new key proves the new key has no duplicates (NULL semantics as Postgres: rows with a NULL key column
                   never conflict unless NULLS NOT DISTINCT) -> "unique (proven)", no query.
2. sample probe  - ``... TABLESAMPLE SYSTEM (p) ... GROUP BY key HAVING count(*) > 1 LIMIT 1``; a hit is a proof.
3. full probe    - the same over the whole table under ``statement_timeout`` = cap; with a btree index that leads with
                   key columns the group aggregate streams in index order, so ``LIMIT 1`` stops at the first duplicate.
                   Finished without a hit -> "unique (checked)"; cut at the cap -> "undetermined" (twin verdict stands).

Everything runs in a READ ONLY transaction with lock_timeout (AccessShareLock only). PRIMARY KEY also checks NULLs.
"""
from __future__ import annotations

import re
import time

from pglast import parse_sql

from .probe import _dp, _index_keys, _rel


def derive_unique(sql: str) -> dict | None:
    """{"table", "keys" (SQL exprs), "cols" (plain column names or None per key), "where", "nnd", "pk", "kind"}"""
    try:
        tree = parse_sql(sql)
    except Exception:                        # noqa: BLE001
        return None
    if len(tree) != 1:
        return None
    st = tree[0].stmt
    kind = type(st).__name__
    if kind == "IndexStmt":
        if not st.unique:
            return None
        if (st.accessMethod or "btree") != "btree":
            return None
        keys = _index_keys(st.indexParams)
        if not keys:
            return None
        cols = [p.name if (p.expr is None and p.name) else None for p in st.indexParams]
        return {"table": _rel(st.relation), "keys": [_strip_order(k) for k in keys], "cols": cols,
                "where": _dp(st.whereClause) if st.whereClause is not None else None,
                "nnd": bool(getattr(st, "nulls_not_distinct", False)), "pk": bool(getattr(st, "primary", False)),
                "kind": "index"}
    if kind != "AlterTableStmt" or len(st.cmds or ()) != 1:
        return None
    cmd = st.cmds[0]
    if getattr(cmd.subtype, "name", str(cmd.subtype)) != "AT_AddConstraint":
        return None
    c = cmd.def_
    ct = getattr(c.contype, "name", str(c.contype))
    if ct not in ("CONSTR_PRIMARY", "CONSTR_UNIQUE") or not c.keys or c.indexname:
        return None
    cols = [k.sval for k in c.keys]
    return {"table": _rel(st.relation), "keys": [f'"{x}"' for x in cols], "cols": cols, "where": None,
            "nnd": bool(getattr(c, "nulls_not_distinct", False)), "pk": ct == "CONSTR_PRIMARY", "kind": "constraint"}


def _strip_order(k: str) -> str:
    return re.sub(r"\s+(DESC|ASC)?\s*(NULLS (FIRST|LAST))?\s*$", "", re.sub(r"\s+DESC(\s+NULLS (FIRST|LAST))?$|\s+NULLS (FIRST|LAST)$", "", k)).strip()


def queries(d: dict, sample_pct: float | None) -> str:
    keys = ", ".join(d["keys"])
    conds = []
    if not d["nnd"] and not d["pk"]:
        conds += [f"({k}) IS NOT NULL" for k in d["keys"]]
    if d["where"]:
        conds.append(f"({d['where']})")
    w = (" WHERE " + " AND ".join(conds)) if conds else ""
    ts = f" TABLESAMPLE SYSTEM ({sample_pct:g})" if sample_pct else ""
    return f"SELECT 1 FROM ONLY {d['table']}{ts}{w} GROUP BY {keys} HAVING count(*) > 1 LIMIT 1"


class DupProber:
    def __init__(self, prober, cap_s: float = 20.0, sample_rows: int = 400_000, log=None):
        self.p = prober
        self.cap_s = cap_s
        self.sample_rows = sample_rows
        self.log = log or (lambda *_: None)
        self.history: list[dict] = []

    def _catalog(self, table: str):
        c = self.p.conn()
        r = c.execute("SELECT c.reltuples::float8, c.relpages FROM pg_class c WHERE c.oid = %s::regclass", (table,)).fetchone()
        idx = c.execute(
            "SELECT i.indisunique, i.indisvalid, i.indpred IS NOT NULL, i.indexprs IS NOT NULL, "
            "  (SELECT array_agg(a.attname ORDER BY k.o) FROM unnest(i.indkey::int2[]) WITH ORDINALITY k(n, o) "
            "     JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.n WHERE k.o <= i.indnkeyatts), "
            "  coalesce(i.indnullsnotdistinct, false), am.amname "
            "FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_am am ON am.oid = ic.relam "
            "WHERE i.indrelid = %s::regclass", (table,)).fetchall()
        nn = {row[0] for row in c.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                                          "AND attnotnull AND NOT attisdropped", (table,)).fetchall()}
        return (float(r[0]) if r else 0.0), idx, nn

    def check(self, d: dict) -> dict:
        """{"status": "duplicates"|"unique_proven"|"unique_checked"|"undetermined"|"error", "seconds", "tier", ...}"""
        t0 = time.perf_counter()
        out = {"table": d["table"], "keys": d["keys"], "status": "undetermined", "tier": None, "queries": []}
        try:
            reltuples, idx, notnull = self._catalog(d["table"])
        except Exception as exc:             # noqa: BLE001
            out.update(status="error", error=str(exc).strip().splitlines()[0][:200], seconds=time.perf_counter() - t0)
            self.history.append(out); return out
        plain = [x for x in d["cols"] if x]
        # 1. static proof
        if plain and len(plain) == len(d["cols"]):
            for uniq, valid, partial, exprs, cols, nnd, am in idx:
                if not (uniq and valid and not partial and not exprs and cols):
                    continue
                if set(cols) <= set(plain):
                    if d["nnd"] and not nnd and not set(cols) <= notnull:
                        continue
                    if d["pk"] and not set(plain) <= notnull:
                        break                   # PK also needs NOT NULL: fall through to the queries
                    out.update(status="unique_proven", tier="static", proof=f"existing unique index on ({', '.join(cols)})",
                               seconds=time.perf_counter() - t0)
                    self.history.append(out); return out
        # PK: NULLs are a failure too
        if d["pk"]:
            nulls = [k for k, col in zip(d["keys"], d["cols"]) if not (col and col in notnull)]
            if nulls:
                q = f"SELECT 1 FROM ONLY {d['table']} WHERE " + " OR ".join(f"({k}) IS NULL" for k in nulls) + " LIMIT 1"
                r = self._run(q, self.cap_s, out)
                if r == "hit":
                    out.update(status="duplicates", tier="pk-null", sqlstate="23502", seconds=time.perf_counter() - t0)
                    self.history.append(out); return out
        # 2. sample probe
        if reltuples > 4 * self.sample_rows:
            pct = max(0.5, min(50.0, 100.0 * self.sample_rows / reltuples))
            r = self._run(queries(d, pct), self.cap_s / 4, out)
            if r == "hit":
                out.update(status="duplicates", tier="sample", sample_pct=pct, sqlstate="23505", seconds=time.perf_counter() - t0)
                self.history.append(out); return out
        # 3. full probe, bounded; stream in index order when a btree index leads with key columns (early exit)
        lead = {cols[0] for uniq, valid, partial, exprs, cols, nnd, am in idx if valid and not partial and cols and am == "btree"}
        stream = bool(plain) and any(c in lead for c in plain)
        keys = d["keys"]
        if stream:
            first = next(c for c in plain if c in lead)
            keys = [f'"{first}"'] + [k for k in d["keys"] if k != f'"{first}"']
        dd = dict(d, keys=keys)
        left = max(1.0, self.cap_s - (time.perf_counter() - t0))
        r = self._run(queries(dd, None), left, out, stream=stream)
        if r == "hit":
            out.update(status="duplicates", tier="full-stream" if stream else "full", sqlstate="23505")
        elif r == "none":
            out.update(status="unique_checked", tier="full")
        elif r == "timeout":
            out.update(status="undetermined", tier="full-cap")
        else:
            out.update(status="error")
        out["seconds"] = time.perf_counter() - t0
        self.history.append(out)
        return out

    def _run(self, q: str, cap: float, out: dict, stream: bool = False) -> str:
        c = self.p.conn()
        rec = {"query": q, "cap_s": round(cap, 2), "stream": stream}
        t0 = time.perf_counter()
        res = "error"
        try:
            with c.transaction():
                c.execute("SET TRANSACTION READ ONLY")
                c.execute(f"SET LOCAL lock_timeout = '{int(self.p.lock_timeout_ms)}ms'")
                c.execute(f"SET LOCAL statement_timeout = '{int(cap * 1000)}ms'")
                c.execute("SET LOCAL jit = off")
                if stream:
                    c.execute("SET LOCAL enable_hashagg = off")
                    c.execute("SET LOCAL enable_seqscan = off")
                    c.execute("SET LOCAL max_parallel_workers_per_gather = 0")
                else:
                    c.execute("SET LOCAL work_mem = '256MB'")
                    c.execute("SET LOCAL max_parallel_workers_per_gather = 4")
                row = c.execute(q).fetchone()
                res = "hit" if row else "none"
        except Exception as exc:             # noqa: BLE001 - a probe never breaks a check
            msg = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            res = "timeout" if "statement timeout" in msg else "error"
            if res == "error":
                rec["error"] = msg[:200]
        rec["seconds"] = round(time.perf_counter() - t0, 4)
        rec["result"] = res
        out["queries"].append(rec)
        return res
