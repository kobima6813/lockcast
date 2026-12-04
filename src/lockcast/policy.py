"""Frozen danger rule (v3/v4): production-equivalent stall relative to traffic, not a raw lab clock.

Defaults match v3/GATES.md: 100 blocked queries, default 100 conflicting qps (so 1.0 production
second when the profile has no workload sample), 50 ms noise floor.
"""
from __future__ import annotations

DEFAULT_CONFLICTING_QPS = 100.0
DANGER_BLOCKED_QUERIES = 100.0
STALL_FLOOR_S = 0.05


def _table_entry(profile: dict | None, table: str) -> dict:
    wl = (profile or {}).get("workload") or {}
    tables = wl.get("tables") or {}
    if table in tables:
        return tables[table]
    short = table.split(".", 1)[-1]
    for k, v in tables.items():
        if k == short or k.endswith("." + short):
            return v
    return {}


def conflicting_qps(profile: dict | None, table: str = "", blocks: str = "read+write") -> float:
    """Queries per second that would queue behind this stall."""
    t = _table_entry(profile, table)
    scans = float(t.get("scans_per_s") or 0.0)
    writes = float(t.get("rows_written_per_s") or 0.0)
    if "read" in (blocks or "read+write"):
        q = scans + writes
    else:
        q = writes or scans
    return q if q > 0 else DEFAULT_CONFLICTING_QPS


def budget_seconds(profile: dict | None, table: str = "", blocks: str = "read+write") -> float:
    qps = conflicting_qps(profile, table, blocks)
    return max(STALL_FLOOR_S, DANGER_BLOCKED_QUERIES / max(qps, 1e-9))


def blocked_queries(stall_s_prod: float, profile: dict | None, table: str = "", blocks: str = "read+write") -> float:
    return max(stall_s_prod, 0.0) * conflicting_qps(profile, table, blocks)


def is_dangerous(stall_s_prod: float, profile: dict | None = None, table: str = "", blocks: str = "read+write") -> bool:
    if stall_s_prod < STALL_FLOOR_S:
        return False
    return blocked_queries(stall_s_prod, profile, table, blocks) >= DANGER_BLOCKED_QUERIES


def speed_factor(prod_bench: dict | None, this_bench: dict | None) -> float:
    """Production seconds per this-host second, median over probes both sides ran."""
    if not prod_bench or not this_bench:
        return 1.0
    ratios = []
    for name in ("cpu", "seq", "upd"):
        a = (prod_bench.get(name) or {}).get("seconds")
        b = (this_bench.get(name) or {}).get("seconds")
        if a and b and b > 0:
            ratios.append(float(a) / float(b))
    if not ratios:
        return 1.0
    ratios.sort()
    return ratios[len(ratios) // 2]


def speed_note(profile_sf: float, probe_sf: float, tolerance: float = 1.3) -> str | None:
    """A warning for when the live probe and the profile's benchmark disagree about how fast production is.

    The probe takes the best of a few short runs, so on a production core that is shared with other work it can miss a
    steady slowdown (measured: production 2x slower, probe said 1.0, the profile's benchmark said 1.97). The profile can be
    hours old. The forecast uses the probe; this note tells the reader which way the risk goes."""
    if not profile_sf or not probe_sf or profile_sf <= 0 or probe_sf <= 0:
        return None
    ratio = max(profile_sf, probe_sf) / min(profile_sf, probe_sf)
    if ratio <= tolerance:
        return None
    hi, lo = ("profile", "probe") if profile_sf > probe_sf else ("probe", "profile")
    return (f"production speed is uncertain: the profile benchmark says {profile_sf:.2f}x the twin host and the live probe "
            f"says {probe_sf:.2f}x. The forecast uses the probe. If production is busy now, durations can be up to "
            f"{ratio:.1f}x longer (the {hi} reading is the slower one); re-profile at a busy hour for a conservative check")
