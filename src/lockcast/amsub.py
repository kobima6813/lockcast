"""M5c measured-row pricing for hash/BRIN substitutes.

A hash or BRIN stand-in is priced as (measured substitute bytes / measured rows) × production rows,
on a twin whose count(*) is within 2% of the request. This is not L.json × (twin_hash / twin_btree)
and not a fitted multiplier. Hash bytes follow row count, not key width.
"""
from __future__ import annotations

MIN_TWIN_ROWS = 10_000  # below this, hash bucket rounding is too noisy; do not substitute
ROW_TOL = 0.02


def within(got: int, want: int, tol: float = ROW_TOL) -> bool:
    if want <= 0:
        return got == 0
    return abs(got - want) / want <= tol


def bytes_at_production(measured_bytes: int, measured_rows: int, prod_rows: int) -> float:
    if measured_rows <= 0:
        raise ValueError("measured_rows must be positive")
    return float(measured_bytes) / float(measured_rows) * float(prod_rows)


def _norm(s: str) -> str:
    return "".join(ch for ch in s if ch not in " ()").lower()


def _has(use, attr, key: str) -> bool:
    return any(_norm(x if isinstance(x, str) else x[0]) == _norm(key) for x in getattr(use, attr, []) or [])


def eligible_forms(candidate, uses_on_table: list, col_stats: dict | None) -> list[str]:
    """Which access methods can replace a one-key btree for this workload. Multi-key and INCLUDE stay btree."""
    keys = list(getattr(candidate, "keys", None) or [])
    if len(keys) != 1 or getattr(candidate, "include", None):
        return []
    key = keys[0]
    forms = []
    if any(_has(u, "eq", key) for u in uses_on_table) and not any(
            _has(u, a, key) for u in uses_on_table for a in ("rng", "order", "group", "minmax")):
        forms.append("hash")
    corr = (col_stats or {}).get("correlation")
    if corr is not None and abs(float(corr)) >= 0.95 and any(_has(u, "rng", key) for u in uses_on_table) and not any(
            _has(u, a, key) for u in uses_on_table for a in ("order", "group")):
        forms.append("brin")
    return forms
