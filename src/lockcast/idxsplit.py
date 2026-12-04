"""M2 key-only identity for index-build forecasts (stage 1 passed, stage 2 passed on synthetic data).

    build(full) ≈ build(key-only) + scan(full) − scan(key-only)

Measured in raw host seconds on the twin, then scaled by production/twin rows and the
host-speed factor. This is a cost decomposition (scan vs sort/build), not a fitted multiplier.
"""
from __future__ import annotations

import time
import statistics

from pglast import parse_sql
from pglast.ast import IndexStmt

from .pgconn import connect


def predict(build_key: float, scan_full: float, scan_key: float) -> float:
    return max(build_key + scan_full - scan_key, 0.0)


def parse_index(sql: str) -> dict | None:
    """Return {table, keys, where, unique, last} for a plain CREATE INDEX, else None."""
    try:
        tree = parse_sql(sql)
    except Exception:  # noqa: BLE001
        return None
    if len(tree) != 1 or not isinstance(tree[0].stmt, IndexStmt):
        return None
    st = tree[0].stmt
    if getattr(st, "concurrent", False):
        return None
    am = (st.accessMethod or "btree") if hasattr(st, "accessMethod") else "btree"
    if am not in (None, "", "btree"):
        return None
    rv = st.relation
    schema = rv.schemaname or "public"
    table = f"{schema}.{rv.relname}"
    keys, last = [], None
    from pglast.stream import RawStream
    rs = RawStream()
    for p in st.indexParams or []:
        if p.expr is not None:
            k = rs(p.expr)
        elif p.name:
            k = p.name
        else:
            return None
        keys.append(k)
        last = k
    if not keys:
        return None
    where = rs(st.whereClause) if st.whereClause is not None else None
    return {"table": table, "keys": keys, "where": where, "unique": bool(st.unique), "last": last}


def _time(conn, sql: str, tx: bool = False) -> float:
    if tx:
        conn.execute("BEGIN")
    t0 = time.perf_counter()
    conn.execute(sql)
    dt = time.perf_counter() - t0
    if tx:
        conn.execute("ROLLBACK")
    return dt


def _idents(keys: list[str]) -> tuple[str, str, str, str]:
    """Return (full projection, temp projection aliases, full index expr, temp index expr)."""
    sels, tmp_cols, full_idx, tmp_idx = [], [], [], []
    for i, k in enumerate(keys):
        alias = f"_k{i}"
        simple = bool(__import__("re").fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k))
        sels.append(k if simple else f"{k} AS {alias}")
        tmp_cols.append(k if simple else alias)
        full_idx.append(k)
        tmp_idx.append(k if simple else alias)
    return ", ".join(sels), ", ".join(tmp_cols), "(" + ", ".join(full_idx) + ")", "(" + ", ".join(tmp_idx) + ")"


def measure(conn, table: str, keys: list[str], where: str | None, unique: bool, last: str,
            reps: int = 2) -> dict:
    """Time the four pieces on an already-loaded twin. Leaves no index behind."""
    w = f" WHERE {where}" if where else ""
    proj, _, full_expr, tmp_expr = _idents(keys)
    tmp = "_lc_m2_key"
    last_full = last
    last_tmp = last if __import__("re").fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", last) else "_k%d" % (len(keys) - 1)
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    conn.execute(f"CREATE TEMP TABLE {tmp} AS SELECT {proj} FROM {table}")
    conn.execute(f"ANALYZE {tmp}")
    _time(conn, f"SELECT count(({last_full})) FROM {table}{w}")
    _time(conn, f"SELECT count(({last_tmp})) FROM {tmp}{w}")
    runs = {"build_full": [], "build_key": [], "scan_full": [], "scan_key": []}
    uq = "UNIQUE " if unique else ""
    for r in range(reps):
        order = [("full", table, full_expr, last_full), ("key", tmp, tmp_expr, last_tmp)]
        if r % 2:
            order = list(reversed(order))
        for kind, tab, expr, last_col in order:
            runs[f"scan_{kind}"].append(_time(conn, f"SELECT count(({last_col})) FROM {tab}{w}"))
            runs[f"build_{kind}"].append(
                _time(conn, f"CREATE {uq}INDEX _lc_m2_tmp ON {tab} {expr}{w}", tx=True))
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    med = {k: statistics.median(v) for k, v in runs.items()}
    pred = predict(med["build_key"], med["scan_full"], med["scan_key"])
    return {"median": med, "predicted_s": pred, "reps": reps}


def apply_to_forecasts(fcs, dsn: str, twin_rows: dict, prod_rows: dict,
                       speed_factor: float, settings: list[str] | None = None, max_growth: float | None = 10.0) -> None:
    """Replace CREATE INDEX point forecasts with the M2 identity, scaled to production, in raw seconds."""
    idx = []
    for fc in fcs:
        if fc.error:
            continue
        if getattr(fc, "probe", None) and isinstance(fc.probe, dict) and fc.probe.get("full"):
            continue  # a full-size rehearsal already replaced this forecast
        sql = getattr(fc, "full_sql", None) or fc.sql or ""
        info = parse_index(sql)
        if not info:
            continue
        idx.append((fc, info))
    if not idx:
        return
    conn = connect(dsn, autocommit=True, app="lockcast-m2")
    try:
        for s in settings or []:
            try:
                conn.execute(s)
            except Exception:  # noqa: BLE001
                pass
        # identity was validated with serial maintenance workers
        conn.execute("SET max_parallel_maintenance_workers = 0")
        conn.execute("SET max_parallel_workers_per_gather = 0")
        conn.execute("SET statement_timeout = '600s'")
        for fc, info in idx:
            tab = info["table"]
            bare = tab.split(".", 1)[-1]
            tr = twin_rows.get(tab) or twin_rows.get(bare) or twin_rows.get(f"public.{bare}")
            pr = prod_rows.get(tab) or prod_rows.get(bare) or prod_rows.get(f"public.{bare}") or 0
            if not tr or tr < 1000:
                continue
            g0 = max(float(pr) / float(tr), 1.0) if pr else 1.0
            if max_growth and g0 > max_growth:
                # v0.10.6 (F3): the identity was validated at small growth; far beyond it (cache, sort and heap I/O
                # effects) the calibrated ladder forecast stands
                fc.notes.append(f"M2 key-only identity not applied: {g0:.1f}x row growth is above {max_growth:g}x")
                continue
            try:
                m = measure(conn, tab, info["keys"], info["where"], info["unique"], info["last"])
            except Exception:  # noqa: BLE001
                continue
            if m["predicted_s"] <= 0:
                continue
            g = max(float(pr) / float(tr), 1.0) if pr else 1.0
            new = m["predicted_s"] * g * (speed_factor or 1.0)
            import math
            sig = 0.15
            fc.notes.append(
                f"M2 key-only identity: {m['predicted_s']:.3f} s on the twin × {g:.2f} row growth "
                f"→ {new:.3f} s (ladder said {fc.seconds:.3f} s)")
            fc.seconds, fc.lo, fc.hi = new, new * math.exp(-1.645 * sig), new * math.exp(1.645 * sig)
            fc.probe = dict(fc.probe or {}, m2=m | {"growth": g})
    finally:
        conn.close()
