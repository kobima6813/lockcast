"""v10.2 pace probe: detect an outside slowdown of the twin host that lasts a whole measurement.

The repeat filter (model._undisturbed) only catches a run that is slow while its sibling repeats are not. When the host
is slow for minutes (the v10.1 dev rerun: dynamic_ddl_orders twin step 0.125 s -> 13.8 s on every repeat; at 03:55 the
64 MB host-bench scan hit its 120 s timeout), all repeats agree and the forecast is extrapolated from slow numbers.

Detector (uses no truth): right before and right after every timed twin run, a fixed reference workload is timed:
  cpu  - SELECT sum(hashint8(i)) FROM generate_series(1, 200000)                (~10 ms, CPU / steal)
  wal  - INSERT 2,000 rows of 200 bytes into a scratch table, autocommit       (~1.5 ms; WAL/buffer writes; the scratch
         server runs fsync=off, so this sees write-path stalls, not disk flush latency)
  seq  - count(*) over an 80 MB scratch table (> shared_buffers/4, so it streams through a ring buffer from the OS page
         cache, ~20 ms); when the page cache is squeezed or the disk is slow it becomes a disk read and jumps
Its baseline is a low percentile of this host's probe history (persisted per server, so a case that starts inside a
slow window is still compared with the host's normal pace), or the best of the first probes when there is no history.
A run is *disturbed* when either probe, before or after, is more than PACE_RATIO x its baseline and more than PACE_ABS_S
slower. A disturbed run is discarded and repeated after a back-off; when the host stays slow past the wait budget, the
run is kept and flagged so the report says "twin timing disturbed" instead of presenting the number as clean.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field

PACE_RATIO = 3.0
PACE_ABS_S = 0.010
HISTORY_N = 200
BASE_PCT = 0.2
BACKOFF_S = (15.0, 30.0, 60.0)
WAIT_BUDGET_S = 180.0
PACE_DB = "pace_lockcast"   # not under any twin prefix, so twin cleanup never drops it
_CPU_SQL = "SELECT sum(hashint8(i)) FROM generate_series(1, 200000) AS i"
_WAL_SQL = "INSERT INTO lockcast_pace_w SELECT i, repeat('x', 200) FROM generate_series(1, 2000) AS i"
_SEQ_SQL = "SELECT count(*) FROM lockcast_pace_r"
COMPS = ("cpu", "wal", "seq")


def _pct(xs: list[float], p: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(p * (len(s) - 1)))]


@dataclass
class PaceSample:
    cpu: float
    wal: float
    seq: float | None = None
    at: float = field(default_factory=time.time)


class Pacer:
    """Keeps the host's pace baseline and judges probe samples. ``probe`` returns a PaceSample (or None on error)."""

    def __init__(self, probe, store: str | None = None, ratio: float = PACE_RATIO, abs_s: float = PACE_ABS_S,
                 sleep=time.sleep, wait_budget_s: float = WAIT_BUDGET_S, backoff=BACKOFF_S):
        self.probe, self.store, self.ratio, self.abs_s = probe, store, ratio, abs_s
        self.sleep, self.wait_left, self.backoff = sleep, wait_budget_s, tuple(backoff)
        self.history: dict[str, list[float]] = {k: [] for k in COMPS}
        self.local: dict[str, list[float]] = {k: [] for k in COMPS}
        self.events: list[dict] = []            # every disturbed probe, for the report
        if store and os.path.exists(store):
            try:
                h = json.load(open(store))
                self.history = {k: [float(x) for x in h.get(k, [])][-HISTORY_N:] for k in COMPS}
            except (OSError, ValueError):
                pass

    # ---- baseline -------------------------------------------------------------------
    def warm(self, n: int = 5) -> None:
        for _ in range(n):
            self._take()

    def baseline(self, comp: str) -> float | None:
        cands = []
        if len(self.history[comp]) >= 10:
            cands.append(_pct(self.history[comp], BASE_PCT))
        if self.local[comp]:
            cands.append(min(self.local[comp]))
        return min(cands) if cands else None

    def _take(self) -> PaceSample | None:
        s = self.probe()
        if s is None:
            return None
        for k in COMPS:
            if getattr(s, k) is None:
                continue
            self.local[k].append(getattr(s, k))
            self.history[k].append(getattr(s, k))
            self.history[k] = self.history[k][-HISTORY_N:]
        return s

    def save(self) -> None:
        if not self.store:
            return
        try:
            os.makedirs(os.path.dirname(self.store), exist_ok=True)
            tmp = self.store + f".{os.getpid()}"
            json.dump(self.history, open(tmp, "w"))
            os.replace(tmp, self.store)
        except OSError:
            pass

    # ---- judging --------------------------------------------------------------------
    def off(self, s: PaceSample | None) -> dict | None:
        """None when the sample is on pace, else {comp: ratio} for the components that are off."""
        if s is None:
            return None
        bad = {}
        for k in COMPS:
            b = self.baseline(k)
            v = getattr(s, k)
            if v is not None and b and v > self.ratio * b and v - b > self.abs_s:
                bad[k] = round(v / b, 1)
        return bad or None

    def run(self, fn, what: str = "run"):
        """Run ``fn`` between two pace probes; repeat it after a back-off while the host is off pace.
        Returns (result, disturbed: dict | None)."""
        tries = 0
        while True:
            pre = self.off(self._take())
            res = fn()
            post = self.off(self._take())
            bad = pre or post
            if not bad:
                return res, None
            self.events.append({"what": what, "try": tries, "pre": pre, "post": post, "at": time.time()})
            wait = self.backoff[min(tries, len(self.backoff) - 1)] if self.backoff else 0.0
            if tries >= len(self.backoff) or wait > self.wait_left:
                return res, bad
            self.wait_left -= wait
            self.sleep(wait)
            tries += 1


def store_path(dsn: str) -> str:
    h = hashlib.sha1(dsn.encode()).hexdigest()[:12]
    return os.path.join(os.path.expanduser("~"), ".cache", "lockcast", f"pace_{h}.json")


def make_probe(admin_dsn_for, connect):
    """Probe on the twin server. ``admin_dsn_for(db)`` gives a DSN for a database; the scratch database and table
    are created on first use (they hold only probe rows and are truncated after every probe)."""
    state = {"conn": None}

    def _conn():
        if state["conn"] is None:
            adm = connect(admin_dsn_for("postgres"), autocommit=True, app="lockcast-pace")
            if not adm.execute("SELECT 1 FROM pg_database WHERE datname = %s", (PACE_DB,)).fetchone():
                try:
                    adm.execute(f"CREATE DATABASE {PACE_DB}")
                except Exception:
                    pass                                  # created concurrently by another run
            adm.close()
            c = connect(admin_dsn_for(PACE_DB), autocommit=True, app="lockcast-pace")
            c.execute("SET statement_timeout = '10s'")
            c.execute("CREATE TABLE IF NOT EXISTS lockcast_pace_w (i int, p text)")
            if not c.execute("SELECT 1 FROM pg_class WHERE relname = 'lockcast_pace_r'").fetchone():
                try:
                    c.execute("CREATE TABLE lockcast_pace_r AS SELECT i, repeat('y', 180) AS p "
                              "FROM generate_series(1, 400000) AS i")
                    c.execute("VACUUM ANALYZE lockcast_pace_r")
                except Exception:
                    pass
            state["conn"] = c
        return state["conn"]

    def timed(c, sql):
        # a probe that hits its 10 s statement timeout is the strongest "off pace" signal there is (v10.1, 03:55:
        # the 64 MB host-bench scan hit 120 s); it counts as the time it took, not as a probe error
        t0 = time.perf_counter()
        try:
            c.execute(sql)
        except Exception as exc:
            if getattr(exc, "sqlstate", None) != "57014":      # query_canceled (statement_timeout)
                raise
        return time.perf_counter() - t0

    def probe() -> PaceSample | None:
        try:
            c = _conn()
            cpu = timed(c, _CPU_SQL)
            wal = timed(c, _WAL_SQL)
            c.execute("TRUNCATE lockcast_pace_w")
            seq = timed(c, _SEQ_SQL)
            return PaceSample(cpu, wal, seq)
        except Exception:
            state["conn"] = None
            return None

    return probe
