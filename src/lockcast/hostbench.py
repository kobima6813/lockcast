"""Host-speed microbenchmark, run during profile and again on the twin host.

Probes are the ones frozen in v3/GATES.md. They use TEMP tables only; they never touch user data.
"""
from __future__ import annotations

import time

from .pgconn import connect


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


_CACHE: dict[tuple, dict] = {}


def run_probes(dsn: str, repeats: int = 3, use_cache: bool = True, agg: str = "median") -> dict:
    """Return {"cpu": {"seconds": ...}, "seq": {...}, "upd": {...}, "ok": bool}."""
    key = (dsn, repeats, agg)
    if use_cache and key in _CACHE:
        return _CACHE[key]
    out: dict = {"ok": False, "repeats": repeats}
    try:
        conn = connect(dsn, autocommit=True, app="lockcast-hostbench")
        conn.execute("SET statement_timeout = '120s'")
        conn.execute("SET lock_timeout = '2s'")
        out["cpu"] = {"seconds": round(_time(conn, "SELECT sum(hashint8(i)) FROM generate_series(1, 2000000) AS i", n=repeats, agg=agg), 6)}
        # 8192 pages * 8 kB = 64 MB
        setup_seq = """
        DROP TABLE IF EXISTS lockcast_bench_seq;
        CREATE TEMP TABLE lockcast_bench_seq AS
          SELECT i, repeat('x', 200) AS p FROM generate_series(1, 87380) AS i;
        VACUUM lockcast_bench_seq;
        """
        out["seq"] = {"seconds": round(_time(conn, "SELECT count(*) FROM lockcast_bench_seq", setup=setup_seq, n=repeats, agg=agg), 6)}
        setup_upd = """
        DROP TABLE IF EXISTS lockcast_bench_upd;
        CREATE TEMP TABLE lockcast_bench_upd AS SELECT i, 0 AS v FROM generate_series(1, 20000) AS i;
        """
        out["upd"] = {"seconds": round(_time(conn, "UPDATE lockcast_bench_upd SET v = v + 1", setup=setup_upd, n=repeats, agg=agg), 6)}
        conn.close()
        out["ok"] = True
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    if use_cache and out.get("ok"):
        _CACHE[key] = out
    return out


def run_probes_robust(dsn: str, rounds: int = 3, repeats: int = 5, pause_s: float = 1.0) -> dict:
    """v9: the twin-host benchmark taken ``rounds`` times (each best-of-``repeats``), keeping each probe's fastest
    round. A transient stall of the twin server (checkpoint, a database being dropped) only ever makes a probe
    slower, and one slow round used to scale every forecast of a run by the same wrong factor (seen in v9 dev:
    0.80 on an idle host whose true factor was 1.00)."""
    best: dict | None = None
    for k in range(max(1, rounds)):
        b = run_probes(dsn, repeats=repeats, use_cache=False, agg="min")
        if not b.get("ok"):
            continue
        if best is None:
            best = b
        else:
            for name in ("cpu", "seq", "upd"):
                if b[name]["seconds"] < best[name]["seconds"]:
                    best[name] = b[name]
        if k + 1 < rounds:
            time.sleep(pause_s)
    if best is None:
        return {"ok": False}
    best = dict(best, rounds=rounds)
    return best


def cpu_ratio_now(prod_dsn: str, twin_dsn: str, rounds: int = 5) -> float | None:
    """v10: production seconds per twin-host second, measured now with the read-only CPU probe only (no temp tables,
    no data touched on production; READ ONLY transaction with lock_timeout), interleaved, best of ``rounds`` each.
    Returns None when either side cannot be measured; clamped to [0.5, 2.0]."""
    q = "SELECT sum(hashint8(i)) FROM generate_series(1, 2000000) AS i"
    best = {"p": None, "t": None}
    conns = {}
    try:
        for side, dsn in (("p", prod_dsn), ("t", twin_dsn)):
            c = connect(dsn, autocommit=True, app="lockcast-hostbench-now")
            c.execute("SET statement_timeout = '20s'")
            c.execute("SET lock_timeout = '100ms'")
            c.execute("SET jit = off")
            c.execute("SET max_parallel_workers_per_gather = 0")
            conns[side] = c
        for _ in range(rounds):
            for side in ("p", "t"):
                c = conns[side]
                with c.transaction():
                    c.execute("SET TRANSACTION READ ONLY")
                    t0 = time.perf_counter()
                    c.execute(q).fetchone()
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
