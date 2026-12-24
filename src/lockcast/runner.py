"""Run a migration on a twin database and record what it actually did.

For every statement: how long it ran, which relation locks it held (read from pg_locks, both
at the end of the statement and sampled from a second connection while it ran), which tables
it read or wrote and how many tuples, which tables or indexes it rewrote (relfilenode changed),
and how much WAL it wrote. Nothing is inferred from the SQL text.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

import psycopg

from .locks import RANK
from .pgconn import connect, fetchall, is_connection_loss, scalar
from .sqlsplit import Statement


def _record_stmt_error(r: "StmtRun", exc: psycopg.Error) -> None:
    """A lost connection is a tool error, not a migration that 'fails'."""
    if is_connection_loss(exc):
        raise exc
    r.error, r.sqlstate = _first_line(exc), exc.sqlstate

_CATALOG_SQL = """
SELECT c.oid::bigint, n.nspname, c.relname, c.relkind::text, c.relfilenode::bigint,
       coalesce(i.indrelid, o.oid, c.oid)::bigint AS table_oid
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_index i ON i.indexrelid = c.oid
LEFT JOIN pg_class o ON o.reltoastrelid = c.oid AND c.relkind = 't'
WHERE c.relkind IN ('r', 'i', 'm', 'p', 'I', 't')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
"""

# Tuples a statement touched, per table: flushed counters plus this backend's pending ones.
# Index entries are counted too, because an index-only scan reads a whole table's worth of
# keys without fetching a single heap tuple.
_STATS_SQL = """
SELECT a.relid::bigint,
       coalesce(a.seq_tup_read, 0) + coalesce(x.seq_tup_read, 0),
       coalesce(a.idx_tup_fetch, 0) + coalesce(x.idx_tup_fetch, 0),
       coalesce(ix.returned, 0),
       coalesce(a.n_tup_ins, 0) + coalesce(x.n_tup_ins, 0),
       coalesce(a.n_tup_upd, 0) + coalesce(x.n_tup_upd, 0),
       coalesce(a.n_tup_del, 0) + coalesce(x.n_tup_del, 0),
       coalesce(io.heap_blks_read, 0) + coalesce(io.toast_blks_read, 0)
         + greatest(coalesce(pg_stat_get_xact_blocks_fetched(a.relid), 0) - coalesce(pg_stat_get_xact_blocks_hit(a.relid), 0), 0)
FROM pg_stat_all_tables a
LEFT JOIN pg_stat_xact_all_tables x ON x.relid = a.relid
LEFT JOIN pg_statio_all_tables io ON io.relid = a.relid
LEFT JOIN (SELECT i.relid, sum(coalesce(i.idx_tup_read, 0) + coalesce(pg_stat_get_xact_tuples_returned(i.indexrelid), 0)) AS returned
           FROM pg_stat_all_indexes i GROUP BY i.relid) ix ON ix.relid = a.relid
WHERE a.schemaname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
"""

_OWN_LOCKS_SQL = """
SELECT relation::bigint, mode, granted FROM pg_locks
WHERE pid = pg_backend_pid() AND locktype = 'relation'
  AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""

_PID_LOCKS_SQL = """
SELECT relation::bigint, mode, granted, transactionid::text FROM pg_locks
WHERE pid = %s AND ((locktype = 'relation'
  AND database = (SELECT oid FROM pg_database WHERE datname = current_database())) OR locktype = 'transactionid')
"""


@dataclass
class LockObs:
    table: str               # schema.name of the table whose traffic is affected
    obj: str                 # the locked object itself (the table, or one of its indexes)
    kind: str                # relkind of the locked object
    mode: str
    held_s: float            # time held inside the statement
    at_end: bool             # still held when the statement finished (kept until commit)
    new: bool = True         # first taken by this statement (not inherited from the transaction)


@dataclass
class StmtRun:
    index: int
    seconds: float = 0.0
    commit_s: float = 0.0
    in_tx: bool = False              # ran inside a transaction that continues after it
    wrapped: bool = False            # ran alone in its own transaction
    locks: list[LockObs] = field(default_factory=list)
    tuples: dict[str, dict] = field(default_factory=dict)
    blocks: dict[str, int] = field(default_factory=dict)      # table -> heap and TOAST blocks read
    rewrote: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    wal_bytes: int = 0
    lock_timeout: str = "0"
    statement_timeout: str = "0"
    transactions: int = 1                # transactions the statement itself committed (batched loops)
    error: str | None = None
    sqlstate: str | None = None
    skipped: bool = False


@dataclass
class RunResult:
    stmts: list[StmtRun]
    groups: list[list[int]]          # statement positions that share one transaction
    failed: bool
    seconds: float
    waited_s: float = 0.0            # time the migration itself spent waiting for locks


class Observer(threading.Thread):
    """Samples the migration backend's relation locks from a second connection."""

    def __init__(self, dsn: str, pid: int, interval: float = 0.002):
        super().__init__(daemon=True)
        self.dsn, self.pid, self.interval = dsn, pid, interval
        self.changes: list[tuple[float, frozenset]] = []
        self.xids: list[tuple[float, str]] = []       # (first seen, transaction id) of the migration backend
        self._halt = threading.Event()
        self.error: str | None = None
        self.poll_s: float | None = None              # v10.1: smoothed time between two polls

    def run(self):
        try:
            conn = connect(self.dsn, autocommit=True, app="lockcast-observer")
            cur = conn.cursor()
            last = None
            seen_xids: set[str] = set()
            prev_t = None
            while not self._halt.is_set():
                t = time.perf_counter()
                if prev_t is not None:          # v10.1: typical poll period, for the first-sighting tolerance
                    dt_poll = t - prev_t
                    self.poll_s = dt_poll if self.poll_s is None else 0.9 * self.poll_s + 0.1 * dt_poll
                prev_t = t
                cur.execute(_PID_LOCKS_SQL, (self.pid,))
                rows = cur.fetchall()
                cur_set = frozenset((r[0], r[1], r[2]) for r in rows if r[3] is None)
                for r in rows:
                    if r[3] is not None and r[3] not in seen_xids:
                        seen_xids.add(r[3])
                        self.xids.append((t, r[3]))
                if cur_set != last:
                    self.changes.append((t, cur_set))
                    last = cur_set
                dt = self.interval - (time.perf_counter() - t)
                if dt > 0:
                    time.sleep(dt)
            self.changes.append((time.perf_counter(), frozenset()))
            conn.close()
        except Exception as exc:  # the run is still usable without samples
            self.error = str(exc)

    def stop(self):
        self._halt.set()
        self.join(timeout=5)

    def transactions(self, t0: float, t1: float) -> int:
        """Distinct write transactions the backend was seen in between t0 and t1 (a lower bound)."""
        return sum(1 for ts, _ in self.xids if t0 <= ts <= t1)

    def held(self, t0: float, t1: float) -> dict[tuple, float]:
        """(relation, mode, granted) -> seconds present between t0 and t1."""
        out: dict[tuple, float] = {}
        for key, (secs, _first) in self.presence(t0, t1).items():
            out[key] = secs
        return out

    def presence(self, t0: float, t1: float) -> dict[tuple, tuple[float, float]]:
        """(relation, mode, granted) -> (seconds present between t0 and t1, first sighting clipped to t0).

        v10.1 fix: the observer appends only when the lock set changes, so the last entry is a segment that is
        still open when the statement returns. It used to get zero length (end = its own start), which dropped
        every lock still held at statement end down to the stretch before the last set change (lockto_2: 0.05
        of the statement). The open segment now ends at t1."""
        out: dict[tuple, tuple[float, float]] = {}
        ch = list(self.changes)
        for k, (ts, cur_set) in enumerate(ch):
            te = ch[k + 1][0] if k + 1 < len(ch) else max(ts, t1)
            a, b = max(ts, t0), min(te, t1)
            if b <= a:
                continue
            for key in cur_set:
                secs, first = out.get(key, (0.0, a))
                out[key] = (secs + (b - a), min(first, a))
        return out


def resolve_tx_mode(statements: list[Statement], requested: str, declared: str | None) -> str:
    """How the migration runner wraps this file: "written", "file" or "statement"."""
    if any(s.tx for s in statements):
        return "written"
    if requested in ("file", "statement"):
        return requested
    if declared == "none":
        return "statement"
    if declared == "file":
        return "file"
    if any(s.no_tx for s in statements):
        return "statement"
    return "file"


class MigrationRunner:
    def __init__(self, dsn: str, settings: list[str] | None = None, observe: bool = True,
                 sample_interval: float = 0.002):
        self.dsn = dsn
        self.settings = settings or []
        self.observe = observe
        self.sample_interval = sample_interval

    def run(self, statements: list[Statement], tx_mode: str, stop_on_error: bool = True) -> RunResult:
        conn = connect(self.dsn, autocommit=True, app="lockcast-migration")
        obs = None
        try:
            vnum = int(scalar(conn, "SHOW server_version_num"))
            if vnum >= 150000:
                conn.execute("SET stats_fetch_consistency = none")
            try:
                conn.execute("SET track_io_timing = on")
            except psycopg.Error:
                pass
            for s in self.settings:
                try:
                    conn.execute(s)
                except psycopg.Error:
                    pass
            pid = scalar(conn, "SELECT pg_backend_pid()")
            if self.observe:
                obs = Observer(self.dsn, pid, self.sample_interval)
                obs.start()
                time.sleep(0.01)
            return self._run(conn, obs, statements, tx_mode, stop_on_error, vnum)
        finally:
            if obs is not None:
                obs.stop()
            try:
                conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------------------

    def _catalog(self, conn) -> dict[int, tuple]:
        return {r[0]: r[1:] for r in fetchall(conn, _CATALOG_SQL)}

    def _stats(self, conn, vnum: int) -> dict[int, tuple]:
        if vnum < 150000:
            conn.execute("SELECT pg_stat_clear_snapshot()")
        return {r[0]: r[1:] for r in fetchall(conn, _STATS_SQL)}

    def _run(self, conn, obs, statements, tx_mode, stop_on_error, vnum) -> RunResult:
        runs: list[StmtRun] = []
        groups: list[list[int]] = []
        cur_group: list[int] | None = None
        in_tx = False
        failed = False
        t_begin = time.perf_counter()
        prev_locks: set[tuple] = set()
        tx_new: set[int] = set()         # relations created inside the current transaction
        waited_total = 0.0
        # A RENAME keeps the OID. Attribute its lock and later activity in
        # this file to the profiled name, so the planner loads the real target.
        original: dict[int, tuple] | None = None

        def begin(sql="BEGIN"):
            nonlocal in_tx, cur_group, prev_locks, tx_new
            conn.execute(sql)
            in_tx = True
            cur_group = []
            groups.append(cur_group)
            prev_locks = set()
            tx_new = set()

        def name_of(cat_entry) -> str:
            return f"{cat_entry[0]}.{cat_entry[1]}"

        if tx_mode == "file":
            begin()
        for pos, st in enumerate(statements):
            r = StmtRun(index=st.index)
            runs.append(r)
            if failed:
                r.skipped = True
                continue
            if st.parse_error:
                # Never submit a damaged fragment (e.g. text after NUL removal).
                r.error, r.sqlstate = "cannot parse SQL: " + st.parse_error, "42601"
                failed = True
                continue
            if st.tx == "begin":
                if in_tx:
                    r.skipped = True      # runner already opened the transaction
                else:
                    begin(st.sql)
                continue
            if st.tx == "end":
                if in_tx:
                    t0 = time.perf_counter()
                    try:
                        conn.execute(st.sql)
                    except psycopg.Error as exc:
                        _record_stmt_error(r, exc)
                        failed = True
                    r.commit_s = time.perf_counter() - t0
                    if cur_group:
                        runs[cur_group[-1]].commit_s += r.commit_s
                    in_tx, cur_group = False, None
                else:
                    r.skipped = True
                continue
            wrapped = False
            if not in_tx and not st.no_tx:
                begin()
                wrapped = True
            elif not in_tx:
                tx_new = set()
            try:
                cat0 = self._catalog(conn)
                stats0 = self._stats(conn, vnum)
                lsn0 = scalar(conn, "SELECT pg_current_wal_insert_lsn()")
                r.lock_timeout = scalar(conn, "SHOW lock_timeout")
                r.statement_timeout = scalar(conn, "SHOW statement_timeout")
            except psycopg.Error as exc:
                _record_stmt_error(r, exc)
                failed = True
                break
            t0 = time.perf_counter()
            err = None
            try:
                from .rewrite import sql_for_twin
                conn.execute(sql_for_twin(st.sql))
            except psycopg.Error as exc:
                err = exc
            t1 = time.perf_counter()
            r.seconds = t1 - t0
            r.in_tx = in_tx and not wrapped
            r.wrapped = wrapped
            if err is not None:
                _record_stmt_error(r, err)
                failed = True
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except psycopg.Error:
                        pass
                    in_tx, cur_group = False, None
                continue
            # what the statement did
            own = set()
            if in_tx:
                own = {tuple(x) for x in fetchall(conn, _OWN_LOCKS_SQL)}
            cat1 = self._catalog(conn)
            stats1 = self._stats(conn, vnum)
            lsn1 = scalar(conn, "SELECT pg_current_wal_insert_lsn()")
            r.wal_bytes = int(scalar(conn, "SELECT pg_wal_lsn_diff(%s, %s)", (lsn1, lsn0)) or 0)
            cat = dict(cat0)
            cat.update(cat1)
            if original is None:
                original = cat0
            for oid in original.keys() & cat.keys():
                if original[oid][:2] != cat[oid][:2]:
                    cat[oid] = original[oid][:2] + cat[oid][2:]
            for oid, e in cat1.items():
                if oid not in cat0:
                    r.created.append(name_of(e))
                    tx_new.add(oid)
                elif cat0[oid][3] != e[3] and e[2] in ("r", "m", "i"):
                    r.rewrote.append(name_of(e))
            for oid, e in cat0.items():
                if oid not in cat1:
                    r.dropped.append(name_of(e))
            for oid, s1 in stats1.items():
                s0 = stats0.get(oid, (0, 0, 0, 0, 0, 0, 0))
                d = [max(a - b, 0) for a, b in zip(s1, s0)]
                if any(d) and oid in cat:
                    # an ordinary index scan returns an entry and fetches its tuple: count it once
                    read = int(d[0]) + int(max(d[1], d[2]))
                    if read or d[3] or d[4] or d[5]:
                        r.tuples[name_of(cat[oid])] = {"read": read, "ins": int(d[3]), "upd": int(d[4]), "del": int(d[5])}
                    if d[6]:
                        r.blocks[name_of(cat[oid])] = int(d[6])
            presence = obs.presence(t0, t1) if obs is not None else {}
            sampled = {k: v[0] for k, v in presence.items()}
            # v10.1: a lock that first shows up within one poll period (x2) of t0 cannot be told apart from one
            # taken at t0, so it counts from t0
            tol = 2.0 * (obs.poll_s or obs.interval) if obs is not None else 0.0
            if obs is not None and not in_tx:
                r.transactions = max(1, obs.transactions(t0, t1))
            seen: dict[tuple, LockObs] = {}

            def add(rel, mode, held, at_end, new):
                e = cat.get(rel)
                if e is None or rel in tx_new or e[4] in tx_new:
                    # a relation this transaction created is invisible to every other session
                    # until commit, so a lock on it stalls nobody
                    return
                te = cat.get(e[4], e)
                key = (rel, mode)
                lo = seen.get(key)
                if lo is None:
                    seen[key] = LockObs(table=name_of(te), obj=name_of(e), kind=e[2], mode=mode, held_s=held,
                                        at_end=at_end, new=new)
                else:
                    lo.held_s = max(lo.held_s, held)
                    lo.at_end = lo.at_end or at_end
            for (rel, mode, granted), secs in sampled.items():
                if not granted:
                    waited_total += secs
                    continue
                add(rel, mode, min(secs, r.seconds), False, (rel, mode, True) not in prev_locks)
            for rel, mode, granted in own:
                if not granted:
                    continue
                new = (rel, mode, True) not in prev_locks
                # a lock present at the end but never sampled was taken faster than the sampling
                # interval: count it as held for the whole statement, the conservative reading.
                # v10.1: a sampled lock that is still held at the end counts from its first sighting to the end
                # of the statement (from t0 when first seen within the poll tolerance), not only the sampled sum.
                pr = presence.get((rel, mode, True))
                if pr is None:
                    hs = r.seconds
                else:
                    first = t0 if pr[1] - t0 <= tol else pr[1]
                    hs = max(pr[0], t1 - first)
                add(rel, mode, min(hs, r.seconds), True, new)
            r.locks = sorted(seen.values(), key=lambda lo: (-RANK.get(lo.mode, 0), lo.table, lo.obj))
            if in_tx:
                prev_locks = {(rel, mode, True) for rel, mode, granted in own if granted}
                cur_group.append(pos)
            else:
                groups.append([pos])
            if wrapped:
                tc = time.perf_counter()
                try:
                    conn.execute("COMMIT")
                except psycopg.Error as exc:
                    _record_stmt_error(r, exc)
                    failed = True
                r.commit_s = time.perf_counter() - tc
                in_tx, cur_group = False, None
        if in_tx and not failed:
            tc = time.perf_counter()
            try:
                conn.execute("COMMIT")
            except psycopg.Error as exc:
                failed = True
                if runs:
                    _record_stmt_error(runs[-1], exc)
            dt = time.perf_counter() - tc
            if cur_group:
                runs[cur_group[-1]].commit_s += dt
        elif in_tx:
            try:
                conn.execute("ROLLBACK")
            except psycopg.Error:
                pass
        return RunResult(stmts=runs, groups=[g for g in groups if g], failed=failed,
                         seconds=time.perf_counter() - t_begin, waited_s=waited_total)


def _first_line(exc: Exception) -> str:
    msg = str(exc).strip()
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag else None
    detail = getattr(diag, "message_detail", None) if diag else None
    if primary:
        return primary + (f" ({detail})" if detail else "")
    return msg.split("\n")[0]
