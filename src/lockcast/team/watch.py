# SPDX-License-Identifier: LicenseRef-lockcast-commercial
# Copyright (c) 2026 Yackov Mozgori. Use of this file requires a lockcast Team license: see LICENSE-COMMERCIAL.md
# in the repository root and the LICENSE file in this folder.
"""Lock-holder sampling for the lock-queue forecast (``lockcast profile --watch``). Team feature."""
from __future__ import annotations

import time
from collections import defaultdict

from ..locks import RANK, conflicts
from ..pgconn import fetchall
from ..profile import _thin

# --------------------------------------------------------------------------------------
# workload sampling: who holds locks on each table, and for how long
# --------------------------------------------------------------------------------------

_HOLD_SQL = """
SELECT l.pid, coalesce(i.indrelid, l.relation)::bigint AS rel, l.mode,
       extract(epoch FROM a.xact_start)::float8, a.backend_type
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
LEFT JOIN pg_index i ON i.indexrelid = l.relation
WHERE l.locktype = 'relation' AND l.granted AND l.pid <> pg_backend_pid()
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""

_ACT_SQL = """
SELECT relid::bigint, coalesce(seq_scan, 0) + coalesce(idx_scan, 0),
       coalesce(n_tup_ins, 0) + coalesce(n_tup_upd, 0) + coalesce(n_tup_del, 0)
FROM pg_stat_all_tables
"""

# The three kinds of lock request a migration makes, and which holders make it wait.
REQUESTS = {
    "exclusive": "AccessExclusiveLock",      # most ALTER TABLE forms, DROP, TRUNCATE, VACUUM FULL
    "share": "ShareRowExclusiveLock",        # CREATE INDEX, ADD FOREIGN KEY, CREATE TRIGGER
    "maintenance": "ShareUpdateExclusiveLock",  # CREATE INDEX CONCURRENTLY, VALIDATE CONSTRAINT
}


def _quantiles(xs: list[float]) -> dict:
    if not xs:
        return {"p50": 0.0, "p90": 0.0, "p99": 0.0, "max": 0.0, "busy_fraction": 0.0, "samples": 0, "curve": []}
    s = sorted(xs)
    n = len(s)

    def q(p):
        return s[min(n - 1, int(p * n))]

    return {
        "p50": round(q(0.50), 3), "p90": round(q(0.90), 3), "p99": round(q(0.99), 3), "max": round(s[-1], 3),
        "busy_fraction": round(sum(1 for x in s if x > 0) / n, 4), "samples": n,
        "curve": [round(v, 3) for v in _thin(s, 41)],
    }


def watch(conn, by_oid: dict[int, dict], seconds: float, interval: float = 0.25) -> dict:
    """Sample lock holders; return, per table, how long a new lock request would have waited.

    For a sample taken at time t, the wait of a request that conflicts with a set of holders is
    the time until the last of those holders is gone. Holders are followed across samples by
    (pid, transaction start), so the wait is observed, not modelled. Holders still present when
    sampling stops are counted as ending then, which makes the result a lower bound.
    """
    names = {oid: f'{t["schema"]}.{t["name"]}' for oid, t in by_oid.items()}
    act0 = {r[0]: (r[1], r[2]) for r in fetchall(conn, _ACT_SQL)}
    t_start = time.time()
    samples: list[tuple[float, dict]] = []
    last_seen: dict[tuple, float] = {}
    while True:
        now = time.time()
        if now - t_start >= seconds:
            break
        snap: dict[int, dict[tuple, str]] = defaultdict(dict)
        for pid, rel, mode, xstart, btype in fetchall(conn, _HOLD_SQL):
            if rel not in names:
                continue
            key = (pid, xstart)
            prev = snap[rel].get(key)
            if prev is None or RANK[mode] > RANK[prev]:
                snap[rel][key] = mode
            last_seen[(rel, key)] = now
        samples.append((now, snap))
        time.sleep(max(0.0, interval - (time.time() - now)))
    t_end = time.time()
    act1 = {r[0]: (r[1], r[2]) for r in fetchall(conn, _ACT_SQL)}

    waits: dict[str, dict[str, list[float]]] = defaultdict(lambda: {k: [] for k in REQUESTS})
    touched = {rel for _, snap in samples for rel in snap}
    for ts, snap in samples:
        for rel in touched:
            holders = snap.get(rel, {})
            for kind, req in REQUESTS.items():
                w = 0.0
                for key, mode in holders.items():
                    if conflicts(mode, req):
                        w = max(w, last_seen[(rel, key)] + interval / 2 - ts)
                waits[names[rel]][kind].append(w)
    out_tables: dict[str, dict] = {}
    dur = max(t_end - t_start, 1e-6)
    for oid, name in names.items():
        entry: dict = {}
        if name in waits:
            entry["lock_wait_seconds"] = {k: _quantiles(v) for k, v in waits[name].items()}
        a0, a1 = act0.get(oid), act1.get(oid)
        if a0 and a1:
            entry["scans_per_s"] = round(max(a1[0] - a0[0], 0) / dur, 2)
            entry["rows_written_per_s"] = round(max(a1[1] - a0[1], 0) / dur, 2)
        if entry:
            out_tables[name] = entry
    return {"watch_seconds": round(dur, 1), "interval": interval, "samples": len(samples), "tables": out_tables}
