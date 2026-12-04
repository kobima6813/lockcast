"""Turn twin measurements into a production forecast.

The twin is run at several sizes. For each statement lockcast fits two straight lines:

  work  = how many tuples the statement touches in each table, as a function of that table's
          size (so a predicate that selects a fixed number of rows is not scaled up, and a
          full scan is);
  time  = seconds as a function of work.

Production's time is read off those lines at production's table sizes. A statement that
touches no tuples at any size (a catalog-only change) is forecast as constant, however noisy
its timings are. Locks are not modelled at all: they are the ones Postgres reported on the
twin, and each is held until the transaction it was taken in ends.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field

from .locks import PRETTY, RANK, impact_of
from .runner import RunResult
from .sqlsplit import Statement

Z90 = 1.64485
# Residual floor calibrated on the v2 corpus only (shipped + independent verify_run),
# so a 90% normal interval covers about 90% of those measured stalls. See v3/GATES.md H3.
SIGMA_FLOOR = 0.32

# Pages of a table that do not fit in shared_buffers are charged at this multiple of the
# host-speed sequential-scan probe (the 64 MB probe is typically cache-hot).
OVERFLOW_PAGE_TAX = 6.0
INDEX_OVERFLOW_TAX = 12.0
# Cached-scan floor, seconds per 8 kB page, if the probe is missing or unrealistically fast.
MIN_S_PER_PAGE = 1e-6


@dataclass
class StmtForecast:
    index: int
    line: int
    sql: str
    kind: str
    twin_seconds: float               # median at the largest twin
    seconds: float                    # forecast for production
    lo: float
    hi: float
    scaling: str                      # "constant" | "linear" | "measured"
    growth: float                     # production work / twin work
    work_twin: float
    work_prod: float
    tuples_prod: dict[str, dict]      # table -> {"read":..,"written":..,"locked_rows":..}
    locks: list[dict]
    rewrote: list[str]
    wal_bytes: float
    lock_timeout: str = "0"
    statement_timeout: str = "0"
    transactions: int = 1             # commits inside the statement (a batched loop)
    io_seconds: float = 0.0           # part of ``seconds`` that is production block-read latency
    error: str | None = None
    sqlstate: str | None = None
    notes: list[str] = field(default_factory=list)
    full_sql: str = ""          # fc.sql is the 110-char display text; back_to_back needs the full statement
    v7: dict = field(default_factory=dict)  # v7: inputs of the calibrated physics terms (see calib.apply)
    probe: dict = field(default_factory=dict)  # v8: production read-only probe used for this forecast


@dataclass
class Episode:
    """One uninterrupted stretch during which some traffic on a table has to wait."""
    table: str
    blocks: str                       # "read+write" | "write" | "row-write"
    mode: str                         # strongest lock responsible
    via: str                          # locked object when it is not the table itself
    first_stmt: int                   # statement index that takes the lock
    last_stmt: int                    # statement index after which it is released
    seconds: float
    lo: float
    hi: float
    twin_seconds: float
    wait: dict | None = None          # lock-queue forecast, when the profile has workload samples
    rows_locked: float = 0.0
    rows_fraction: float = 0.0
    lock_timeout: str = "0"


def _median(xs):
    return statistics.median(xs) if xs else 0.0


def _fit_line(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Least squares y = a + b x with a >= 0 and b >= 0."""
    n = len(xs)
    if n == 0:
        return 0.0, 0.0
    if n == 1 or max(xs) - min(xs) <= 1e-12:
        return (ys[0] if n == 1 else _median(ys)), 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx
    a = my - b * mx
    if b < 0:
        return my, 0.0
    if a < 0:
        b = sum(x * y for x, y in zip(xs, ys)) / sum(x * x for x in xs)
        a = 0.0
    return a, b


@dataclass
class Ladder:
    """All runs of one migration: steps[k] holds the repeats at twin size k (0 = largest)."""
    rows: list[dict[str, int]]
    runs: list[list[RunResult]]


# v10 noise rules: tried on dev (internal dev sets) and switched OFF (= v9 behaviour): with the
# small-DB twin floor (twin.py) the integration tests are stable without them, and on the 10 GB dev sets they moved
# 10-50 ms twins both ways (partial indexes 2x over, lower(kind) 3x over) compared with the v9 line fit.
NOISE_FLAT_S = 0.0
NOISE_ANY_S = 0.0
UNSTABLE_MIN_S = 0.01
_LC_STEP = re.compile(r"_lc_step\s+bigint\s*:=\s*(\d+)")
# v10.3: a batched loop whose batches follow each other with no pause is ONE continuous row-lock
# stall from the traffic's side: the next batch locks its rows before a writer queued on the previous batch's rows has
# had any slack. A pause (pg_sleep*) between batches breaks it into per-batch stalls.
_LOOP = re.compile(r"\b(LOOP|WHILE|FOR)\b", re.I)
_COMMIT = re.compile(r"\b(COMMIT|ROLLBACK\s+AND\s+CHAIN|COMMIT\s+AND\s+CHAIN)\b", re.I)
_PAUSE = re.compile(r"\bpg_sleep(_for|_until)?\s*\(", re.I)


def stmt_sql(fc) -> str:
    """Full statement text. fc.sql is truncated to 110 chars (sqlsplit.Statement.short) and often
    loses LOOP/COMMIT/pg_sleep, so back_to_back and loop_pause_s would miss a batched loop."""
    return getattr(fc, "full_sql", None) or getattr(fc, "sql", None) or ""


def back_to_back(sql: str | None, transactions: int = 2) -> bool:
    """True for a statement that commits more than once inside a loop with no pause between the commits."""
    if not sql or transactions <= 1:
        return False
    if not (_LOOP.search(sql) and _COMMIT.search(sql)):
        return False
    if not _PAUSE.search(sql):
        return True
    # A pause shorter than the observer's sampling period is invisible (10 ms changed nothing);
    # a literal pause below MIN_PAUSE_S keeps the loop back-to-back. A non-literal pause is taken at face value.
    lit = _PAUSE_ARG.findall(sql)
    return bool(lit) and sum(float(x) for x in lit) < MIN_PAUSE_S


_PAUSE_ARG = re.compile(r"\bpg_sleep\s*\(\s*([0-9]*\.?[0-9]+)\s*\)", re.I)
MIN_PAUSE_S = 0.1          # shortest pause that separates batches (sampler at ~66 ms)
SAMPLE_PERIOD_S = 0.07     # truth-probe sampling period (truth10b). Not a production cost:
# writers are woken when the lock is released, not on the probe's 70 ms poll. Kept for
# tools that compare against that probe; build_episodes must not add it to the forecast.


def loop_pause_s(sql: str | None) -> float:
    """Constant pause per iteration of a batched loop (sum of literal pg_sleep(x) calls in it); 0 if none."""
    if not sql or not _LOOP.search(sql or ""):
        return 0.0
    return sum(float(x) for x in _PAUSE_ARG.findall(sql))


def hot_run_batches(batches: int, hot_rows: float | None) -> float:
    """Expected number of consecutive batches during which some hot row stays locked.

    ``hot_rows`` is a MEASURED input: the number of distinct rows of the table the application wrote more than once in
    the profile's workload sample (profile.workload.tables[t].hot_rows). Assumption (documented in
    the batch-stall note): hot rows are spread uniformly over the loop's key range, so a batch holds at least
    one with p = 1 - (1 - 1/B)^H, and the stall is the longest run of such batches (Schilling's approximation of the
    expected longest success run, clamped to [1, B]). Without the measurement the whole loop counts (rule:
    every batch is assumed to hold a row some writer is waiting for)."""
    B = max(int(batches), 1)
    if hot_rows is None or B == 1:
        return float(B)
    H = max(float(hot_rows), 0.0)
    if H <= 0:
        return 1.0
    p = 1.0 - (1.0 - 1.0 / B) ** H
    if p >= 1.0 - 1.0 / (B + 1):
        return float(B)
    lam = math.log(1.0 / p)
    L = math.log(B * (1.0 - p)) / lam + 0.5772 / lam - 0.5
    return float(min(max(L, 1.0), B))


def hot_rows_of(workload: dict | None, table: str) -> float | None:
    t = ((workload or {}).get("tables") or {})
    v = t.get(table) or t.get(table.split(".", 1)[-1]) or {}
    h = v.get("hot_rows")
    return float(h) if h is not None else None


def forecast_statements(statements: list[Statement], ladder: Ladder, prod_rows: dict[str, float],
                        speed_factor: float = 1.0, sigma_per_ln: float = 0.07, io: dict | None = None,
                        big_tables: dict[str, float] | None = None) -> list[StmtForecast]:
    out: list[StmtForecast] = []
    nsteps = len(ladder.rows)
    derived: dict[str, float] = {}       # growth of tables this migration created and filled
    added_cols: dict[str, set] = {}      # v6: columns added earlier in this migration, by bare table name
    for pos, st in enumerate(statements):
        newcol_tbl = _newcol_index_table(st, added_cols)
        _note_added_columns(st, added_cols)
        # per step: median seconds, median touched tuples per table, median wal
        secs, wal, tup = [], [], []
        disturbed: list[int] = []
        last_ok = None
        for k in range(nsteps):
            rs = [run.stmts[pos] for run in ladder.runs[k] if pos < len(run.stmts)]
            ok = [r for r in rs if r.error is None and not r.skipped]
            if not ok:
                secs.append(None)
                wal.append(None)
                tup.append({})
                continue
            last_ok = ok[0] if last_ok is None else last_ok
            v, dist = _robust_secs([r.seconds + r.commit_s for r in ok])
            secs.append(v)
            if dist:
                disturbed.append(k)
            wal.append(_median([r.wal_bytes for r in ok]))
            tables = set().union(*[set(r.tuples) for r in ok])
            agg = {}
            for t in tables:
                agg[t] = {f: _median([r.tuples.get(t, {}).get(f, 0) for r in ok]) for f in ("read", "ins", "upd", "del")}
            tup.append(agg)
        top = [run.stmts[pos] for run in ladder.runs[0] if pos < len(run.stmts)]
        err = next((r for r in top if r.error), None)
        if err is None:
            for k in range(1, nsteps):
                err = err or next((r for run in ladder.runs[k] if pos < len(run.stmts)
                                   for r in [run.stmts[pos]] if r.error), None)
        ref = last_ok
        fc = StmtForecast(index=st.index, line=st.line, sql=st.short, kind=st.kind, twin_seconds=secs[0] or 0.0,
                          full_sql=st.sql,
                          seconds=0.0, lo=0.0, hi=0.0, scaling="constant", growth=1.0, work_twin=0.0, work_prod=0.0,
                          tuples_prod={}, locks=[], rewrote=[], wal_bytes=0.0)
        if err is not None and secs[0] is None:
            fc.error, fc.sqlstate = err.error, err.sqlstate
        if ref is None:
            fc.error = fc.error or (err.error if err else None)
            fc.sqlstate = fc.sqlstate or (err.sqlstate if err else None)
            out.append(fc)
            continue
        if st.tx or all(r.skipped for r in top if r is not None):
            fc.scaling = "measured"
            out.append(fc)
            continue
        fc.lock_timeout, fc.statement_timeout = ref.lock_timeout, ref.statement_timeout
        fc.transactions = max(1, int(_median([r.transactions for r in top if r.error is None and not r.skipped] or [1])))
        steps_ok = [k for k in range(nsteps) if secs[k] is not None]

        # ---- work: touched tuples per table, extrapolated along that table's own size
        tables = set().union(*[set(tup[k]) for k in steps_ok]) if steps_ok else set()
        work_k = {k: 0.0 for k in steps_ok}
        work_prod = 0.0
        for t in sorted(tables):
            N = prod_rows.get(t)
            series = {f: [tup[k].get(t, {}).get(f, 0.0) for k in steps_ok] for f in ("read", "ins", "upd", "del")}
            tot = [sum(series[f][j] for f in series) for j in range(len(steps_ok))]
            for j, k in enumerate(steps_ok):
                work_k[k] += tot[j]
            xs = [float(ladder.rows[k].get(t, 0)) for k in steps_ok]
            if (N is None or not any(xs)) and t in derived:
                proj = {f: series[f][0] * derived[t] for f in series}
                fixed = False
            elif N is None or not any(xs):
                # a table the profile does not know (created by this migration): size follows the work
                proj = {f: series[f][0] for f in series}
                fixed = True
            else:
                proj = {}
                for f in series:
                    a, b = _fit_line(xs, series[f])
                    proj[f] = max(a + b * N, series[f][0] if N >= xs[0] else 0.0) if b > 0 else max(series[f][0], 0.0)
                fixed = False
            total_prod = sum(proj.values())
            work_prod += total_prod
            fc.tuples_prod[t] = {"read": proj["read"], "written": proj["ins"] + proj["upd"] + proj["del"],
                                 "locked_rows": proj["upd"] + proj["del"], "fixed": fixed}
        # tables created by the migration and filled from scaled tables: scale their work with the rest
        known = sum(v["read"] + v["written"] for t, v in fc.tuples_prod.items() if not v["fixed"])
        known_twin = sum(sum(tup[steps_ok[0]].get(t, {}).values()) for t, v in fc.tuples_prod.items() if not v["fixed"])
        ratio = (known / known_twin) if known_twin > 0 else 1.0
        for t, v in fc.tuples_prod.items():
            if v["fixed"] and ratio > 1.0:
                work_prod += (v["read"] + v["written"]) * (ratio - 1.0)
                v["read"] *= ratio
                v["written"] *= ratio
                v["locked_rows"] *= ratio
                derived[t] = ratio
        w0 = work_k[steps_ok[0]] if steps_ok else 0.0
        fc.work_twin, fc.work_prod = w0, work_prod
        # v10: lockcast's own key-range loop commits once per batch of `_lc_step` consecutive keys. A twin keeps only
        # part of the key range, so it runs fewer batches than production; on production one batch can hold at most
        # `_lc_step` rows (the key is unique), so production runs at least locked_rows / step batches. Using the
        # twin's batch count made the per-batch row-lock episode grow as the twin shrank (A8 regression at twin 0.02).
        m_step = _LC_STEP.search(st.sql or "")
        if m_step and fc.transactions > 1:
            step = max(int(m_step.group(1)), 1)
            lr = max((v["locked_rows"] for v in fc.tuples_prod.values()), default=0.0)
            fc.transactions = max(fc.transactions, int(math.ceil(lr / step)))

        # ---- time as a function of work
        xs = [work_k[k] for k in steps_ok]
        ys = [secs[k] for k in steps_ok]
        t0 = ys[0]
        unstable = None
        if w0 <= 0 or work_prod <= 0:
            # no tuple was touched: a catalog-only change costs the same at any size ...
            pred = t0
            fc.scaling = "constant"
            fc.growth = 1.0
            # ... unless the timings themselves grow with the twin (file-level work such as
            # dropping or truncating a large table is not visible in tuple counters)
            lock_rows = [sum(ladder.rows[k].get(lo.table, 0) for lo in {l.table: l for l in ref.locks}.values())
                         for k in steps_ok]
            if len(ys) >= 3 and ys[0] > ys[-1] * 1.8 and ys[0] - ys[-1] > 0.03 and ys[0] >= ys[1] >= ys[-1] \
                    and lock_rows[0] > lock_rows[-1] > 0:
                a, b = _fit_line([float(x) for x in lock_rows], ys)
                Nlock = sum(prod_rows.get(t, 0.0) for t in {lo.table for lo in ref.locks})
                if b > 0 and Nlock > lock_rows[0]:
                    pred = a + b * Nlock
                    fc.scaling = "linear"
                    fc.growth = Nlock / max(lock_rows[0], 1)
                    fc.notes.append("cost grows with table size although no tuples are read")
        else:
            a, b = _fit_line(xs, ys)
            growth = work_prod / w0
            fc.growth = growth
            if growth <= 1.0 + 1e-9:
                pred = t0
                fc.scaling = "measured"
            else:
                pred = max(a + b * work_prod, t0)
                fc.scaling = "linear" if b > 0 else "constant"
                if max(ys) < NOISE_ANY_S or (b <= 0 and max(ys) < NOISE_FLAT_S):
                    # v10: the work grows but the twin timings are a few ms, so a line through them (flat, falling or
                    # barely rising) is timer noise, not evidence of a fixed cost (flaky dynamic-DDL integration test at
                    # twin 0.02; a positive slope is trusted above NOISE_ANY_S: round-1 dev partial indexes with 10-40 ms
                    # twins were over-forecast 2x by proportional scaling). Scale the per-work cost of the size that amortises overhead best instead.
                    projs = [y * work_prod / x for x, y in zip(xs, ys) if x > 0]
                    if projs:
                        pred = max(pred, min(projs), t0)
                        fc.scaling = "linear"
                        fc.notes.append("twin timings too short to show the slope; scaled by work")
                # Does one straight line describe all twin sizes? When Postgres switches plan between
                # sizes (merge join here, hash join there) it does not, and no line through these
                # points can be trusted. Then each size is scaled up on its own and the middle one is
                # used, with the spread of the three as the range.
                proj = sorted(y * work_prod / x for x, y in zip(xs, ys) if x > 0)
                fitted = [a + b * x for x in xs]
                resid = max(abs(f - y) / max(y, 1e-9) for f, y in zip(fitted, ys))
                if len(proj) >= 3 and (resid > 0.30 or (b == 0 and max(ys) > 1.5 * min(ys))) and max(ys) > UNSTABLE_MIN_S:
                    # production may run either plan (v10: not below the timer-noise floor, was 0.01 s); assume the slower one
                    pred = max(proj[-1], t0)
                    unstable = (proj[0], proj[-1])
                    fc.scaling = "unstable"
                    fc.notes.append("the cost per row differs between twin sizes (the query plan changes with "
                                    "size); the slowest one is assumed and the range is wide")
        pred *= speed_factor
        extra_sigma = 0.0
        # ---- v6: index on a column added earlier in the same migration. The new column has no statistics
        # and is all NULL, so the build is a full heap scan of the real table plus a trivial sort: scale the
        # largest twin's time in proportion to the table's rows (no intercept), and widen the range.
        if newcol_tbl:
            key = next((t for t in prod_rows if t.split(".")[-1] == newcol_tbl), None)
            nt = float(ladder.rows[0].get(key, 0)) if key else 0.0
            if key and nt > 0 and prod_rows.get(key, 0) > nt:
                prop = t0 * (prod_rows[key] / nt) * speed_factor
                if prop > pred:
                    fc.notes.append("index on a column added in this migration: scaled by the table's rows")
                    pred = prop
                fc.scaling = "linear"
                fc.growth = max(fc.growth, prod_rows[key] / nt)
                extra_sigma = NEWCOL_SIGMA
        # ---- reads of tables that do not fit in shared buffers cost what production's own
        # statistics say a block read costs there, not what it costs on the twin's warm cache
        if io and io.get("extra_us", 0) > 0 and big_tables:
            add = 0.0
            for t in sorted(big_tables):
                bl = [_median([r.blocks.get(t, 0) for r in (run.stmts[pos] for run in ladder.runs[k] if pos < len(run.stmts))
                               if r.error is None and not r.skipped]) for k in steps_ok]
                xs_b = [float(ladder.rows[k].get(t, 0)) for k in steps_ok]
                if not any(bl) or not prod_rows.get(t) or not any(xs_b):
                    continue
                ba, bb = _fit_line(xs_b, [float(x) for x in bl])
                blocks_prod = max(ba + bb * prod_rows[t], bl[0]) if bb > 0 else bl[0]
                add += blocks_prod * io["extra_us"] / 1e6
            if add > 0.001:
                fc.io_seconds = add
                pred += add
                fc.notes.append(f"includes {add:.1f} s of block reads at production's observed "
                                f"{io['prod_us']:.1f} microseconds per block ({io['source']})")
        # ---- FK / VALIDATE scans: a warm compact twin under-reports I/O on tables larger
        # than shared_buffers. Add the overflow-page cost (heap only; TOAST is often not
        # touched) on top of the cache-hot twin scale. CHECK / SET NOT NULL / CREATE INDEX
        # are left to the twin scale so a cache-hot production host is not over-forecast.
        prof = (io or {}).get("profile") if io else None
        sql_u = " ".join(((st.sql if st is not None else "") or fc.sql or "").upper().split())
        if prof and pred >= 0 and ("FOREIGN KEY" in sql_u or "VALIDATE CONSTRAINT" in sql_u):
            add = 0.0
            for tbl in _bulk_scan_tables(st, fc, prod_rows):
                add += overflow_heap_seconds(prof, tbl)
            if add > 0.02:
                fc.io_seconds = (fc.io_seconds or 0.0) + add
                pred += add
                fc.notes.append(
                    f"includes {add:.1f} s of production heap-page overflow I/O that a warm "
                    "twin does not show (FK / VALIDATE scan)"
                )
        # ---- v7: record what the calibrated physics terms need (applied in calib.apply)
        try:
            fc.v7 = _v7_inputs(st, fc, ladder, prod_rows, prof, a if (w0 > 0 and work_prod > 0) else None,
                               b if (w0 > 0 and work_prod > 0) else None, t0, speed_factor, pred)
        except Exception:                     # noqa: BLE001 - diagnostics only
            fc.v7 = {}
        # ---- uncertainty: timing noise at the twin plus distance of the extrapolation
        top_secs = _undisturbed([r.seconds + r.commit_s for r in top if r.error is None and not r.skipped])
        if disturbed:
            fc.notes.append(f"twin timing disturbed at step(s) {disturbed}: repeats differed more than {DISTURB_RATIO:.0f}x, "
                            "so only the runs near the fastest one were used (outside load only adds time)")
        noise = 0.0
        if len(top_secs) >= 2 and min(top_secs) > 0:
            logs = [math.log(max(x, 1e-6)) for x in top_secs]
            noise = statistics.pstdev(logs)
        sigma = math.hypot(max(noise, SIGMA_FLOOR), sigma_per_ln * math.log(max(fc.growth, 1.0)), extra_sigma)
        if pred < 0.02:                      # millisecond-scale statements: scheduler noise dominates
            sigma = max(sigma, 0.5)
        fc.seconds = pred
        fc.lo, fc.hi = pred * math.exp(-Z90 * sigma), pred * math.exp(Z90 * sigma)
        if unstable is not None:
            fc.lo = min(fc.lo, unstable[0] * speed_factor)
            fc.hi = max(fc.hi, unstable[1] * speed_factor)
        # Pauses are not slept on the twin (runner.sql_for_twin). Add the production pause wall-time
        # here; it is deterministic, so the range shifts by the same constant. The per-batch stall
        # in build_episodes subtracts it again.
        pause = loop_pause_s(st.sql)
        if pause > 0 and fc.transactions > 1:
            add_p = pause * fc.transactions
            fc.seconds += add_p
            fc.lo += add_p
            fc.hi += add_p
            fc.notes.append(f"added {pause:.3f}s × {fc.transactions} production batch pauses (not slept on the twin)")
        # ---- WAL scales with work like time does
        wxs = [work_k[k] for k in steps_ok]
        wys = [wal[k] for k in steps_ok]
        if w0 > 0 and work_prod > w0:
            wa, wb = _fit_line(wxs, wys)
            fc.wal_bytes = max(wa + wb * work_prod, wys[0])
        else:
            fc.wal_bytes = wys[0] if wys else 0.0
        # ---- locks: exactly the ones observed at the largest twin
        best: dict[tuple, dict] = {}
        for r in top:
            if r.error is not None:
                continue
            for lo in r.locks:
                key = (lo.table, lo.obj, lo.mode)
                frac = min(lo.held_s / r.seconds, 1.0) if r.seconds > 0 else 1.0
                cur = best.get(key)
                if cur is None:
                    best[key] = {"table": lo.table, "object": lo.obj, "kind": lo.kind, "mode": lo.mode,
                                 "at_end": lo.at_end, "new": lo.new, "held_fraction": frac}
                else:
                    cur["at_end"] = cur["at_end"] or lo.at_end
                    cur["new"] = cur["new"] and lo.new
                    cur["held_fraction"] = max(cur["held_fraction"], frac)
        fc.locks = sorted(best.values(), key=lambda d: (-RANK.get(d["mode"], 0), d["table"], d["object"]))
        seen = []
        for r in top:
            for name in r.rewrote:
                if name not in seen:
                    seen.append(name)
        fc.rewrote = seen
        if fc.v7 is not None and seen:
            fc.v7["rewrote"] = list(seen)
            fc.v7["wal"] = fc.wal_bytes
        if err is not None:
            fc.error, fc.sqlstate = err.error, err.sqlstate
        out.append(fc)
    return out


_TEXT_TYPES_V7 = {"text", "varchar", "bpchar", "name", "citext"}


def _v7_inputs(st, fc, ladder, prod_rows, prof, a, b, t0, speed_factor, pred) -> dict:
    """Inputs for the v7 calibrated terms: index sort size/key kind (F3), partial-index fixed/per-row split (F4),
    rewrite WAL (F2, filled after WAL is known)."""
    sql = (getattr(st, "sql", "") or fc.sql or "").strip()
    out = {"pred": pred, "t0s": t0 * speed_factor, "a": (a * speed_factor) if a is not None else None,
           "b": (b * speed_factor) if b is not None else None, "work_prod": fc.work_prod, "work_twin": fc.work_twin}
    m = _CIDX_RE.match(sql)
    if m:
        tbl = m.group(2).lower()
        key = next((t for t in prod_rows if t.split(".")[-1] == tbl), None)
        cols_sql = m.group(3)
        where = re.search(r"\)\s*WHERE\s+(.*)$", sql, re.I | re.S)
        tp = ((prof or {}).get("tables") or {}).get(key) or {}
        types = {c["name"].lower(): (c.get("base") or c.get("typname") or "") for c in tp.get("columns") or []}
        widths = {c["name"].lower(): float((c.get("stats") or {}).get("avg_width") or 8) for c in tp.get("columns") or []}
        text_key, width = False, 0.0
        for part in _split_top(cols_sql):
            pl = part.strip().strip('"').lower()
            ids = re.findall(r"[a-z_][a-z0-9_$]*", pl)
            if re.search(r"->>|lower\(|upper\(|md5\(|::text|concat|\|\|", pl):
                text_key = True
                width += 32.0
            elif pl in types:
                text_key = text_key or types[pl] in _TEXT_TYPES_V7
                width += widths.get(pl, 8.0)
            else:
                width += sum(widths.get(i, 0.0) for i in ids if i in types) or 8.0
                text_key = text_key or any(types.get(i) in _TEXT_TYPES_V7 for i in ids)
        nt = float(ladder.rows[0].get(key, 0)) if key else 0.0
        out.update({"index": True, "table": key, "n_twin": nt, "n_prod": float(prod_rows.get(key, 0) or 0),
                    "text_key": text_key, "key_width": width, "partial": bool(where),
                    "unique": bool(re.match(r"CREATE\s+UNIQUE", sql, re.I))})
    return out


def _split_top(s: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return out


NEWCOL_SIGMA = 0.45
_ADDCOL_RE = re.compile(r'ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?("?[\w$]+"?\.)?"?([\w$]+)"?\s+(.*)$', re.I | re.S)
_ADDCOL_ITEM = re.compile(r'\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"?([\w$]+)"?\s+(?!CONSTRAINT|PRIMARY|UNIQUE|CHECK|FOREIGN|EXCLUDE)', re.I)
_CIDX_RE = re.compile(r'CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:"?[\w$]+"?\s+)?ON\s+(?:ONLY\s+)?("?[\w$]+"?\.)?"?([\w$]+)"?\s*(?:USING\s+\w+\s*)?\((.*)\)', re.I | re.S)


def _note_added_columns(st, added: dict) -> None:
    m = _ADDCOL_RE.match((getattr(st, "sql", "") or "").strip())
    if not m:
        return
    for item in _ADDCOL_ITEM.finditer(m.group(3)):
        if item.group(1).lower() in ("constraint", "primary", "unique", "check", "foreign", "exclude"):
            continue
        added.setdefault(m.group(2).lower(), set()).add(item.group(1).lower())


def _newcol_index_table(st, added: dict) -> str | None:
    m = _CIDX_RE.match((getattr(st, "sql", "") or "").strip())
    if not m:
        return None
    tbl = m.group(2).lower()
    cols = {c.lower() for c in re.findall(r'[\w$]+', m.group(3))}
    return tbl if cols & added.get(tbl, set()) else None


def _impact(lock: dict) -> set[str]:
    on_index = lock["kind"] in ("i", "I")
    hit = impact_of(lock["mode"], on_index=on_index)
    if lock["kind"] == "m":
        # nothing writes to a materialized view except REFRESH itself, so a lock that only
        # keeps writers out (EXCLUSIVE, taken by REFRESH ... CONCURRENTLY) stalls nobody
        hit = {"read", "write"} if "read" in hit else set()
    return hit



def _block_size(profile: dict | None) -> int:
    if not profile:
        return 8192
    s = (profile.get("settings") or {}).get("block_size")
    if isinstance(s, dict):
        s = s.get("setting")
    try:
        n = int(s)
        return n if n > 0 else 8192
    except (TypeError, ValueError):
        return 8192


def _shared_buffers_bytes(profile: dict | None) -> int:
    if not profile:
        return 128 << 20
    try:
        from .profile import setting_bytes
        return setting_bytes(profile, "shared_buffers", 128 << 20)
    except Exception:
        return 128 << 20


def page_scan_seconds(profile: dict | None, table: str, tax: float | None = None) -> float:
    """Lower bound for a production heap+TOAST scan of ``table``, from profile sizes
    and the host-speed seq probe. Overflow pages (beyond shared_buffers) are taxed
    because a compact warm twin does not show that I/O."""
    if not profile:
        return 0.0
    t = (profile.get("tables") or {}).get(table) or {}
    heap = float(t.get("heap_bytes") or 0) + float(t.get("toast_bytes") or 0)
    if heap <= 0:
        return 0.0
    block = _block_size(profile)
    pages = heap / block
    sb_pages = max(_shared_buffers_bytes(profile) / block, 1.0)
    seq = ((profile.get("host_benchmark") or {}).get("seq") or {}).get("seconds")
    s_per = (float(seq) / 8192.0) if seq and seq > 0 else MIN_S_PER_PAGE
    s_per = max(s_per, MIN_S_PER_PAGE)
    tax = OVERFLOW_PAGE_TAX if tax is None else tax
    return min(pages, sb_pages) * s_per + max(0.0, pages - sb_pages) * s_per * tax


def overflow_heap_seconds(profile: dict | None, table: str, tax: float | None = None) -> float:
    """Cost of heap pages that do not fit in shared_buffers, excluding TOAST."""
    if not profile:
        return 0.0
    t = (profile.get("tables") or {}).get(table) or {}
    heap = float(t.get("heap_bytes") or 0)
    if heap <= 0:
        return 0.0
    block = _block_size(profile)
    pages = heap / block
    sb_pages = max(_shared_buffers_bytes(profile) / block, 1.0)
    seq = ((profile.get("host_benchmark") or {}).get("seq") or {}).get("seconds")
    s_per = (float(seq) / 8192.0) if seq and seq > 0 else MIN_S_PER_PAGE
    s_per = max(s_per, MIN_S_PER_PAGE)
    tax = OVERFLOW_PAGE_TAX if tax is None else tax
    return max(0.0, pages - sb_pages) * s_per * tax


_BULK_SCAN_SQL = (
    "FOREIGN KEY", "VALIDATE CONSTRAINT", "SET NOT NULL", "ADD CONSTRAINT",
    "CREATE INDEX", "REINDEX", "CLUSTER ", "VACUUM FULL", "REFRESH MATERIALIZED",
)
_INDEX_SCAN_SQL = ("CREATE INDEX", "REINDEX", "CLUSTER ", "VACUUM FULL")


def _bulk_scan_tables(st: Statement | None, fc: "StmtForecast", prod_rows: dict[str, float]) -> list[str]:
    sql = " ".join(((st.sql if st is not None else "") or fc.sql or "").upper().split())
    bulk = any(p in sql for p in _BULK_SCAN_SQL)
    out: list[str] = []
    for t, v in (fc.tuples_prod or {}).items():
        N = prod_rows.get(t) or 0.0
        touched = float(v.get("read") or 0) + float(v.get("written") or 0)
        if N and touched >= 0.3 * N:
            out.append(t)
        elif bulk:
            out.append(t)
    return list(dict.fromkeys(out))


DISTURB_RATIO = 4.0      # v10.1: repeats of one twin step differing by more than this are not timing noise
DISTURB_ABS_S = 0.05     # ... and by more than this many seconds (millisecond statements are left to the noise floor)


def _undisturbed(vals: list[float]) -> list[float]:
    """Repeats of one twin step without the runs an outside disturbance slowed down (I/O stall, CPU contention).

    v10.1 (v9h_ec_users_lock_timeout_index on a loaded box): two of three largest-twin runs of a 25 ms CREATE INDEX took
    about 238 s; the median, extrapolated 45x, gave a 10,688 s forecast. Quiet repeats agree within about 10-30%, and a
    disturbance only adds time, so when the spread exceeds DISTURB_RATIO the runs within 1.5x of the fastest are kept."""
    v = [x for x in vals if x is not None]
    if len(v) < 2:
        return v
    lo, hi = min(v), max(v)
    if lo > 0 and hi / lo > DISTURB_RATIO and hi - lo > DISTURB_ABS_S:
        return [x for x in v if x <= 1.5 * lo]
    return v


def _robust_secs(vals: list[float]) -> tuple[float, bool]:
    keep = _undisturbed(vals)
    return _median(keep), len(keep) < len([x for x in vals if x is not None])


def build_episodes(forecasts: list[StmtForecast], groups: list[list[int]], prod_rows: dict[str, float],
                   known_tables: set[str], rowlock_fraction: float = 0.10, workload: dict | None = None) -> list[Episode]:
    """Stretches of blocked traffic, per table. ``groups`` are statement positions per transaction."""
    eps: list[Episode] = []
    for g in groups:
        if not g:
            continue
        fcs = [forecasts[p] for p in g]
        # table-level locks: from the statement that takes the lock to the end of the transaction
        first: dict[tuple[str, str], tuple[int, dict]] = {}
        for j, fc in enumerate(fcs):
            for lk in fc.locks:
                if lk["table"] not in known_tables:
                    continue            # created by this migration: nothing in production uses it yet
                for cls in _impact(lk):
                    key = (lk["table"], cls)
                    cur = first.get(key)
                    stronger = cur is not None and cur[0] == j and (
                        RANK[lk["mode"]], lk.get("held_fraction", 1.0)) > (
                        RANK[cur[1]["mode"]], cur[1].get("held_fraction", 1.0))
                    if cur is None or stronger:
                        first[key] = (j, lk)
        merged: dict[str, dict] = {}
        for (table, cls), (j, lk) in first.items():
            m = merged.setdefault(table, {})
            m[cls] = (j, lk)
        for table, m in merged.items():
            # one episode per distinct start; reads blocked implies writes blocked
            starts = sorted({j for j, _ in m.values()})
            for j in starts:
                classes = {cls for cls, (jj, _) in m.items() if jj == j}
                if "read" in classes:
                    blocks = "read+write"
                elif "write" in classes:
                    if "read" in m and m["read"][0] < j:
                        continue       # already inside a longer read+write episode
                    blocks = "write"
                else:
                    continue
                lk = max((m[c][1] for c in classes), key=lambda d: (RANK[d["mode"]], d.get("held_fraction", 1.0)))
                eps.append(_episode(table, blocks, lk, j, fcs, held_at_end=lk["at_end"]))
        # row locks from UPDATE / DELETE: rows stay locked until the transaction ends
        locked: dict[str, float] = {}
        start_at: dict[str, int] = {}
        for j, fc in enumerate(fcs):
            for t, v in fc.tuples_prod.items():
                if v["locked_rows"] > 0 and t in known_tables:
                    # a loop that commits per batch only ever holds one batch of row locks
                    locked[t] = locked.get(t, 0.0) + v["locked_rows"] / max(fc.transactions, 1)
                    start_at.setdefault(t, j)
        for t, rows in locked.items():
            N = max(prod_rows.get(t, 0.0), 1.0)
            frac = min(rows / N, 1.0)
            j = start_at[t]
            fc = fcs[j]
            # Row locks are held for the statement (and any later statements in the
            # transaction). Danger is stall × conflicting traffic, not a fixed 10% fraction:
            # a long UPDATE that touches 8% of rows still blocks writers to those rows for
            # the whole statement. ``rowlock_fraction`` is kept as a parameter for callers
            # but is not used as a cutoff.
            tail = fcs[j + 1:]
            k = max(fc.transactions, 1)
            span = 1.0
            if back_to_back(stmt_sql(fc), k):
                span = hot_run_batches(k, hot_rows_of(workload, t))
                note = (f"back-to-back batches (no pause between {k} commits): one continuous row-lock stall over "
                        f"{span:.0f} of {k} batches" + ("" if hot_rows_of(workload, t) is not None
                                                        else " (no measured hot-row count: the whole loop counts)"))
                if note not in fc.notes:
                    fc.notes.append(note)
            f = span / k
            pause = loop_pause_s(stmt_sql(fc)) if k > 1 else 0.0
            if pause > 0 and span == 1.0:
                # v10.3+pause: the loop's wall time includes k pauses during which no row lock is held.
                # Stall is the per-batch work only. Do not add SAMPLE_PERIOD_S: that is the truth
                # probe's poll interval, not time a production writer waits after COMMIT.
                f = max(fc.seconds / k - pause, 0.1 * fc.seconds / k) / max(fc.seconds, 1e-12)
            secs = fc.seconds * f + sum(x.seconds for x in tail)
            lo = fc.lo * f + sum(x.lo for x in tail)
            hi = fc.hi * f + sum(x.hi for x in tail)
            tw = fc.twin_seconds * f + sum(x.twin_seconds for x in tail)
            _ = rowlock_fraction
            eps.append(Episode(table=t, blocks="row-write", mode="RowExclusiveLock", via="", first_stmt=fc.index,
                               last_stmt=fcs[-1].index, seconds=secs,
                               lo=lo, hi=hi,
                               twin_seconds=tw, rows_locked=rows, rows_fraction=frac,
                               lock_timeout=fc.lock_timeout))
    return eps


def _episode(table: str, blocks: str, lk: dict, j: int, fcs: list[StmtForecast], held_at_end: bool) -> Episode:
    fc = fcs[j]
    frac = lk.get("held_fraction", 1.0)
    tail = fcs[j + 1:] if held_at_end else []
    secs = frac * fc.seconds + sum(x.seconds for x in tail)
    lo = frac * fc.lo + sum(x.lo for x in tail)
    hi = frac * fc.hi + sum(x.hi for x in tail)
    tw = frac * fc.twin_seconds + sum(x.twin_seconds for x in tail)
    last = fcs[-1].index if held_at_end else fc.index
    via = lk["object"] if lk["object"] != table else ""
    return Episode(table=table, blocks=blocks, mode=lk["mode"], via=via, first_stmt=fc.index, last_stmt=last,
                   seconds=secs, lo=lo, hi=hi, twin_seconds=tw, lock_timeout=fc.lock_timeout)


REQUEST_KIND = {
    "AccessExclusiveLock": "exclusive",
    "ExclusiveLock": "exclusive",
    "ShareRowExclusiveLock": "share",
    "ShareLock": "share",
    "ShareUpdateExclusiveLock": "maintenance",
}


def parse_timeout_ms(value: str) -> float:
    """'0' / '5s' / '250ms' / '1min' as milliseconds; 0 means no timeout."""
    v = (value or "0").strip().lower()
    for suffix, mult in (("ms", 1.0), ("min", 60000.0), ("s", 1000.0), ("h", 3600000.0), ("d", 86400000.0)):
        if v.endswith(suffix):
            try:
                return float(v[: -len(suffix)]) * mult
            except ValueError:
                return 0.0
    try:
        return float(v)
    except ValueError:
        return 0.0


def attach_queue_forecast(episodes: list[Episode], workload: dict | None) -> None:
    """Add the expected wait *before* the lock is granted, from sampled production activity.

    While a migration waits for its lock, every later query that conflicts with the requested
    mode queues behind it, so this wait blocks traffic exactly like the hold does.
    """
    if not workload:
        return
    tables = workload.get("tables", {})
    for ep in episodes:
        if ep.blocks == "row-write":
            continue
        kind = REQUEST_KIND.get(ep.mode)
        w = tables.get(ep.table, {}).get("lock_wait_seconds", {}).get(kind) if kind else None
        if not w or not w.get("samples"):
            continue
        timeout_s = parse_timeout_ms(ep.lock_timeout) / 1000.0
        curve = w.get("curve") or []
        p_timeout = None
        if timeout_s > 0 and curve:
            p_timeout = sum(1 for x in curve if x > timeout_s) / len(curve)

        def cap(x):
            return min(x, timeout_s) if timeout_s > 0 else x
        ep.wait = {"p50": cap(w["p50"]), "p90": cap(w["p90"]), "p99": cap(w["p99"]), "max": cap(w["max"]),
                   "busy_fraction": w.get("busy_fraction", 0.0), "lock_timeout_s": timeout_s,
                   "p_timeout": p_timeout, "samples": w["samples"]}


def pretty_mode(mode: str) -> str:
    return PRETTY.get(mode, mode)
