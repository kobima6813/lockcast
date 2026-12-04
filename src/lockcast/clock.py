"""Official and product duration clock: raw host seconds.

Truth is raw host seconds. Forecast and truth must use the same unit.
The paired-ratio factor f = S_REF/R may be recorded, but it is not the scored unit.
"""

CLOCK = "raw_host_seconds"


def truth_seconds(row: dict) -> float | None:
    """Scored truth stall, in raw host seconds."""
    if row is None:
        return None
    if row.get("stall_s") is not None:
        return float(row["stall_s"])
    return None


def forecast_seconds(row: dict) -> float | None:
    """Scored forecast stall, in raw host seconds (lockcast stall_s / worst episode)."""
    if row is None:
        return None
    if row.get("stall_s") is not None:
        return float(row["stall_s"])
    eps = row.get("episodes") or []
    if eps:
        return float(max(e["seconds"] for e in eps))
    return None


def label_from_raw(row: dict) -> str | None:
    """Prefer the label computed from raw stall_s when both clocks were stored."""
    if row is None:
        return None
    if row.get("label_raw"):
        return row["label_raw"]
    return row.get("label")
