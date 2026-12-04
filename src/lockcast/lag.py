"""Replica apply-lag forecast from WAL volume and a replay rate."""
from __future__ import annotations

# Frozen default when pg_stat_replication is empty: 50 MB/s, with a 2x range.
DEFAULT_REPLAY_BYTES_PER_S = 50 * 1024 * 1024


def replay_rate(profile: dict | None) -> tuple[float, str]:
    prof = profile or {}
    rep = prof.get("replication") or {}
    if rep.get("replay_bytes_per_s"):
        return float(rep["replay_bytes_per_s"]), "pg_stat_replication"
    bench = prof.get("host_benchmark") or {}
    # seq probe reads 64 MB; use that as a loose I/O hint if present
    seq = (bench.get("seq") or {}).get("seconds")
    if seq and seq > 0:
        return (64 * 1024 * 1024) / float(seq), "host_benchmark.seq"
    return float(DEFAULT_REPLAY_BYTES_PER_S), "default_50MiB_s"


def lag_seconds(wal_bytes: float, profile: dict | None = None) -> dict:
    rate, src = replay_rate(profile)
    rate = max(rate, 1.0)
    mid = max(float(wal_bytes), 0.0) / rate
    return {
        "wal_bytes": float(wal_bytes),
        "replay_bytes_per_s": rate,
        "source": src,
        "seconds": mid,
        "lo": mid / 2.0,
        "hi": mid * 2.0,
    }
