"""v5 duration calibration, fitted on development data only (see v5/run/calibrate.py).

A forecast from the twin ladder is multiplied by a per-class factor that may grow with how much of
the touched table does not fit in shared_buffers:

    log(k) = a[class] + b[class] * overflow,   overflow = max(0, heap - shared_buffers) / heap

and its interval is re-widened with the class's cross-validated residual spread. Parameters live in
``calib_v5.json``; with no file (or ``LOCKCAST_CALIB=off``) forecasts are unchanged (v4 behaviour).
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

Z90 = 1.64485
_PATH = Path(__file__).with_name("calib_v10.json")   # v10: v9 + dml factor, exact evidence, dup probe


def classify(sql: str) -> str:
    s = " ".join(re.sub(r"--[^\n]*", "", sql or "").upper().split())
    if not s:
        return "other"
    if "CONCURRENTLY" in s and ("CREATE" in s and "INDEX" in s or s.startswith("REINDEX")):
        return "cic"
    if re.match(r"^CREATE (UNIQUE )?INDEX", s):
        return "unique" if " UNIQUE " in f" {s} " else "create_index"
    if s.startswith("REINDEX") or s.startswith("CLUSTER") or s.startswith("VACUUM FULL") or "VACUUM (FULL" in s:
        return "rebuild"
    if s.startswith("ALTER TABLE"):
        if "FOREIGN KEY" in s or "REFERENCES" in s or "VALIDATE CONSTRAINT" in s:
            return "fk_validate" if ("FOREIGN KEY" in s or "VALIDATE" in s) else "other"
        if re.search(r"ADD (CONSTRAINT \S+ )?(UNIQUE|PRIMARY KEY)", s):
            return "unique"
        if re.search(r"ADD (CONSTRAINT \S+ )?CHECK", s) or "SET NOT NULL" in s:
            return "check"
        if " TYPE " in s or "SET DATA TYPE" in s or re.search(r"ADD (COLUMN )?\S+ .*(DEFAULT|GENERATED|SERIAL)", s):
            return "rewrite"
        return "other"
    if s.startswith("UPDATE") or s.startswith("DELETE") or s.startswith("INSERT"):
        return "dml"
    if s.startswith("REFRESH MATERIALIZED VIEW") or s.startswith("CREATE MATERIALIZED VIEW"):
        return "mv"
    return "other"


_cache: dict | None = None


def params() -> dict | None:
    global _cache
    if os.environ.get("LOCKCAST_CALIB", "").lower() in ("off", "0", "none"):
        return None
    if _cache is None:
        alt = os.environ.get("LOCKCAST_CALIB_FILE")
        p = Path(alt) if alt else _PATH
        try:
            _cache = json.loads(p.read_text()) if p.exists() else {}
        except (OSError, ValueError):
            _cache = {}          # a damaged calibration file must not stop a check
        if not isinstance(_cache, dict):
            _cache = {}
    return _cache or None


def overflow(profile: dict | None, table: str) -> float:
    if not profile or not table:
        return 0.0
    t = (profile.get("tables") or {}).get(table) or {}
    heap = float(t.get("heap_bytes") or 0) + float(t.get("index_bytes") or 0) * 0.0
    if heap <= 0:
        return 0.0
    try:
        from .profile import setting_bytes
        sb = setting_bytes(profile, "shared_buffers", 128 << 20)
    except Exception:
        sb = 128 << 20
    return max(0.0, heap - sb) / heap


def factor(cls: str, ovf: float, p: dict | None = None) -> tuple[float, float | None]:
    """(multiplier, sigma or None) for a class."""
    p = p if p is not None else params()
    if not p:
        return 1.0, None
    c = (p.get("classes") or {}).get(cls) or (p.get("classes") or {}).get("_default")
    if not c:
        return 1.0, None
    return math.exp(float(c.get("a", 0.0)) + float(c.get("b", 0.0)) * ovf), c.get("sigma")


def main_table(fc) -> str:
    best, bt = "", -1.0
    for t, v in (getattr(fc, "tuples_prod", None) or {}).items():
        n = float(v.get("read") or 0) + float(v.get("written") or 0)
        if n > bt:
            best, bt = t, n
    return best


def physics_factor(v: dict, seconds: float, ph: dict | None) -> tuple[float, list[str]]:
    """v7 calibrated physics terms (parameters fitted on development data only, see v7/run/calibrate7.py).

    F4 partial index: the build of a partial index is a full heap scan plus a sort of the matching rows only, so the
       ladder's intercept (fixed per-statement overhead) is not scaled; the per-row part is: t = a + b * work
       is replaced by t0 * work_prod / work_twin when ``partial_prop`` is set (no intercept), or kept.
    F3 index sort: the sort is n log n, not linear in n: the share ``s`` of the build that is sorting grows by
       ln(n_prod) / ln(n_twin). ``s`` depends on the key kind (collatable text keys sort with strcoll and dominate).
    F2 table rewrite: a rewrite writes the whole table and its indexes again; on production it cannot go faster than
       the host's rewrite throughput R (bytes of WAL per second, measured on development rewrites):
       t >= wal_bytes / R.
    """
    if not ph or not v or seconds <= 0:
        return seconds, []
    notes = []
    f = seconds
    if v.get("index") and v.get("partial") and ph.get("partial_prop") and v.get("work_twin"):
        alt = (v.get("t0s") or 0.0) * (v.get("work_prod") or 0.0) / max(v["work_twin"], 1e-9)
        if alt > 0:
            f = f * alt / max(v.get("pred") or f, 1e-9)
            notes.append("partial index: per-row cost scaled without the fixed overhead")
    if v.get("index") and (v.get("n_twin") or 0) > 1 and (v.get("n_prod") or 0) > v["n_twin"]:
        sh = float(ph.get("s_text" if v.get("text_key") else "s_fixed") or 0.0)
        if sh > 0:
            g = math.log(v["n_prod"]) / math.log(max(v["n_twin"], 2.0))
            f *= 1.0 + sh * (g - 1.0)
            notes.append(f"index sort grows n log n (sort share {sh:.2f}, x{1.0 + sh * (g - 1.0):.2f})")
    if v.get("rewrote") and ph.get("rewrite_bps") and (v.get("wal") or 0) > 0:
        floor = float(v["wal"]) / float(ph["rewrite_bps"])
        if floor > f:
            notes.append(f"table rewrite of {v['wal'] / 1e9:.2f} GB at the host's rewrite rate: {floor:.1f} s")
            f = floor
    return f, notes


def apply(fcs, profile: dict | None) -> None:
    """Calibrate statement forecasts in place; keep the raw values for audit/CV."""
    p = params()
    for fc in fcs:
        fc.raw_seconds, fc.raw_lo, fc.raw_hi = fc.seconds, fc.lo, fc.hi
        if p and p.get("physics") and not fc.error and fc.seconds > 0:
            f2, notes = physics_factor(getattr(fc, "v7", None) or {}, fc.seconds, p["physics"])
            if f2 != fc.seconds:
                r = f2 / fc.seconds
                fc.seconds, fc.lo, fc.hi = f2, fc.lo * r, fc.hi * r
                fc.notes.extend(notes)
        fc.calib_class = classify(fc.sql)
        fc.calib_table = main_table(fc)
        fc.calib_overflow = overflow(profile, fc.calib_table)
        if not p or fc.error or fc.seconds <= 0:
            fc.calib_k = 1.0
            continue
        k, sigma = factor(fc.calib_class, fc.calib_overflow, p)
        fc.calib_k = k
        fc.seconds = fc.seconds * k
        if sigma:
            # keep at least the ladder's own spread
            raw_sig = math.log(max(fc.raw_hi, 1e-9) / max(fc.raw_seconds, 1e-9)) / Z90 if fc.raw_seconds > 0 else 0.0
            sig = max(float(sigma), raw_sig)
            fc.lo, fc.hi = fc.seconds * math.exp(-Z90 * sig), fc.seconds * math.exp(Z90 * sig)
        else:
            fc.lo, fc.hi = fc.lo * k, fc.hi * k
