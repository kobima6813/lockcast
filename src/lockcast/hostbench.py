"""Host-speed microbenchmark.

``lockcast profile`` (production, default): a read-only CPU probe only — ``SELECT`` in a
``READ ONLY`` transaction. No temp tables, no ``DROP``, no ``VACUUM``, no ``UPDATE``.

``lockcast check`` on the twin host, and ``lockcast profile --temp-table-probes`` when
explicitly opted in: the same CPU probe plus sequential-scan and update probes against
TEMP tables. Every ``DROP`` / ``VACUUM`` / ``UPDATE`` / ``SELECT`` of those tables is
schema-qualified as ``pg_temp.<name>``, so a permanent user table of the same name is
never touched. Unqualified ``DROP TABLE IF EXISTS`` is unsafe: on the first iteration,
before ``pg_temp`` exists, PostgreSQL resolves the name through ``search_path``.
"""
from __future__ import annotations

import time

from .pgconn import connect

_CPU_SQL = "SELECT sum(hashint8(i)) FROM generate_series(1, 2000000) AS i"
_SEQ = "lockcast_bench_seq"
_UPD = "lockcast_bench_upd"

# 8192 pages * 8 kB = 64 MB. Names are always pg_temp-qualified on DROP/VACUUM/DML/SELECT.
_SETUP_SEQ = f"""
DROP TABLE IF EXISTS pg_temp.{_SEQ};
CREATE TEMP TABLE {_SEQ} AS
  SELECT i, repeat('x', 200) AS p FROM generate_series(1, 87380) AS i;
VACUUM pg_temp.{_SEQ};
"""
_SQL_SEQ = f"SELECT count(*) FROM pg_temp.{_SEQ}"
_SETUP_UPD = f"""
DROP TABLE IF EXISTS pg_temp.{_UPD};
CREATE TEMP TABLE {_UPD} AS SELECT i, 0 AS v FROM generate_series(1, 20000) AS i;
"""
_SQL_UPD = f"UPDATE pg_temp.{_UPD} SET v = v + 1"


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    return xs[len(xs) // 2]


def _exec_script(conn, script: str) -> None:
    for part in script.split(";"):
        s = part.strip()
        if s:
            conn.execute(s)


def _time(conn, sql: str, setup: str | None = None, n: int = 3, agg: str = "median") -> float:
    times = []
    for _ in range(n):
        if setup:
            _exec_script(conn, setup)
        t0 = time.perf_counter()
        conn.execute(sql)
        times.append(time.perf_counter() - t0)
    return min(times) if agg == "min" else _median(times)


def _time_cpu_readonly(conn, n: int = 3, agg: str = "median") -> float:
    """Time the CPU probe inside READ ONLY transactions. Fetches the result so the query runs."""
    times = []
    for _ in range(n):
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            t0 = time.perf_counter()
            conn.execute(_CPU_SQL).fetchone()
            times.append(time.perf_counter() - t0)
    return min(times) if agg == "min" else _median(times)


_CACHE: dict[tuple, dict] = {}


def _prepare_readonly(conn) -> None:
    conn.execute("SET default_transaction_read_only = on")
    conn.execute("SET statement_timeout = '120s'")
    conn.execute("SET lock_timeout = '2s'")
    conn.execute("SET jit = off")
    conn.execute("SET max_parallel_workers_per_gather = 0")


def run_cpu_probes(dsn: str, repeats: int = 3, use_cache: bool = True, agg: str = "median") -> dict:
    """Read-only host probe: CPU only. Safe on production and on a read-only replica."""
    key = (dsn, repeats, agg, "cpu")
    if use_cache and key in _CACHE:
        return _CACHE[key]
    out: dict = {"ok": False, "repeats": repeats, "probes": "cpu"}
    try:
        conn = connect(dsn, autocommit=True, app="lockcast-hostbench")
        try:
            _prepare_readonly(conn)
            out["cpu"] = {"seconds": round(_time_cpu_readonly(conn, n=repeats, agg=agg), 6)}
            out["ok"] = True
        finally:
            conn.close()
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    if use_cache and out.get("ok"):
        _CACHE[key] = out
    return out


def run_probes(dsn: str, repeats: int = 3, use_cache: bool = True, agg: str = "median") -> dict:
    """Full host probe: CPU plus pg_temp sequential-scan and update tables.

    Writes TEMP tables only. Call this on the twin host, or on production only when the
    operator opted in with ``--temp-table-probes``. Never issues unqualified DROP/VACUUM/UPDATE.
    """
    key = (dsn, repeats, agg, "full")
    if use_cache and key in _CACHE:
        return _CACHE[key]
    out: dict = {"ok": False, "repeats": repeats, "probes": "full"}
    try:
        conn = connect(dsn, autocommit=True, app="lockcast-hostbench")
        try:
            conn.execute("SET statement_timeout = '120s'")
            conn.execute("SET lock_timeout = '2s'")
            out["cpu"] = {"seconds": round(_time(conn, _CPU_SQL, n=repeats, agg=agg), 6)}
            out["seq"] = {"seconds": round(_time(conn, _SQL_SEQ, setup=_SETUP_SEQ, n=repeats, agg=agg), 6)}
            out["upd"] = {"seconds": round(_time(conn, _SQL_UPD, setup=_SETUP_UPD, n=repeats, agg=agg), 6)}
            out["ok"] = True
        finally:
            conn.close()
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    if use_cache and out.get("ok"):
        _CACHE[key] = out
    return out


def run_probes_robust(dsn: str, rounds: int = 3, repeats: int = 5, pause_s: float = 1.0,
                      temp_tables: bool = True) -> dict:
    """v9: the host benchmark taken ``rounds`` times (each best-of-``repeats``), keeping each probe's fastest
    round. A transient stall of the server (checkpoint, a database being dropped) only ever makes a probe
    slower, and one slow round used to scale every forecast of a run by the same wrong factor (seen in v9 dev:
    0.80 on an idle host whose true factor was 1.00).

    ``temp_tables=True`` (twin host, or profile with ``--temp-table-probes``): CPU + pg_temp seq/upd.
    ``temp_tables=False`` (``lockcast profile`` default): read-only CPU probe only.
    """
    probe = run_probes if temp_tables else run_cpu_probes
    names = ("cpu", "seq", "upd") if temp_tables else ("cpu",)
    best: dict | None = None
    for k in range(max(1, rounds)):
        b = probe(dsn, repeats=repeats, use_cache=False, agg="min")
        if not b.get("ok"):
            continue
        if best is None:
            best = b
        else:
            for name in names:
                if b[name]["seconds"] < best[name]["seconds"]:
                    best[name] = b[name]
        if k + 1 < rounds:
            time.sleep(pause_s)
    if best is None:
        return {"ok": False, "probes": "full" if temp_tables else "cpu"}
    best = dict(best, rounds=rounds)
    return best


def cpu_ratio_now(prod_dsn: str, twin_dsn: str, rounds: int = 5) -> float | None:
    """v10: production seconds per twin-host second, measured now with the read-only CPU probe only (no temp tables,
    no data touched on production; READ ONLY transaction with lock_timeout), interleaved, best of ``rounds`` each.
    Returns None when either side cannot be measured; clamped to [0.5, 2.0]."""
    best = {"p": None, "t": None}
    conns = {}
    try:
        for side, dsn in (("p", prod_dsn), ("t", twin_dsn)):
            c = connect(dsn, autocommit=True, app="lockcast-hostbench-now")
            c.execute("SET statement_timeout = '20s'")
            c.execute("SET lock_timeout = '100ms'")
            c.execute("SET jit = off")
            c.execute("SET max_parallel_workers_per_gather = 0")
            c.execute("SET default_transaction_read_only = on")
            conns[side] = c
        for _ in range(rounds):
            for side in ("p", "t"):
                c = conns[side]
                with c.transaction():
                    c.execute("SET TRANSACTION READ ONLY")
                    t0 = time.perf_counter()
                    c.execute(_CPU_SQL).fetchone()
                    dt = time.perf_counter() - t0
                best[side] = dt if best[side] is None else min(best[side], dt)
    except Exception:                        # noqa: BLE001
        return None
    finally:
        for c in conns.values():
            try:
                c.close()
            except Exception:                # noqa: BLE001
                pass
    if not best["p"] or not best["t"]:
        return None
    return max(0.5, min(2.0, best["p"] / best["t"]))
