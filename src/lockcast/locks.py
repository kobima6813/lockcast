"""Postgres table-level lock modes and what each one blocks.

The conflict matrix is the one documented in the Postgres manual (13.3.1, Table-Level
Locks). lockcast never guesses which lock a statement takes: it reads that from pg_locks
on the twin. This module only translates an observed lock into what application traffic
would have to wait.
"""
from __future__ import annotations

MODES = [
    "AccessShareLock",
    "RowShareLock",
    "RowExclusiveLock",
    "ShareUpdateExclusiveLock",
    "ShareLock",
    "ShareRowExclusiveLock",
    "ExclusiveLock",
    "AccessExclusiveLock",
]
RANK = {m: i for i, m in enumerate(MODES)}

PRETTY = {
    "AccessShareLock": "ACCESS SHARE",
    "RowShareLock": "ROW SHARE",
    "RowExclusiveLock": "ROW EXCLUSIVE",
    "ShareUpdateExclusiveLock": "SHARE UPDATE EXCLUSIVE",
    "ShareLock": "SHARE",
    "ShareRowExclusiveLock": "SHARE ROW EXCLUSIVE",
    "ExclusiveLock": "EXCLUSIVE",
    "AccessExclusiveLock": "ACCESS EXCLUSIVE",
}

_C = {
    "AccessShareLock": {"AccessExclusiveLock"},
    "RowShareLock": {"ExclusiveLock", "AccessExclusiveLock"},
    "RowExclusiveLock": {"ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"},
    "ShareUpdateExclusiveLock": {
        "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock",
    },
    "ShareLock": {
        "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareRowExclusiveLock", "ExclusiveLock",
        "AccessExclusiveLock",
    },
    "ShareRowExclusiveLock": {
        "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock",
        "AccessExclusiveLock",
    },
    "ExclusiveLock": {
        "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock",
        "ExclusiveLock", "AccessExclusiveLock",
    },
    "AccessExclusiveLock": set(MODES),
}


def conflicts(a: str, b: str) -> bool:
    """True when a session holding ``a`` makes a session requesting ``b`` wait."""
    return b in _C[a]


# What ordinary application statements need on the table they touch.
READ_NEEDS = "AccessShareLock"        # SELECT
WRITE_NEEDS = "RowExclusiveLock"      # INSERT / UPDATE / DELETE
MAINT_NEEDS = "ShareUpdateExclusiveLock"  # VACUUM, ANALYZE, CREATE INDEX CONCURRENTLY, most safe DDL


def blocks_reads(mode: str) -> bool:
    return conflicts(mode, READ_NEEDS)


def blocks_writes(mode: str) -> bool:
    return conflicts(mode, WRITE_NEEDS)


def blocks_maintenance(mode: str) -> bool:
    return conflicts(mode, MAINT_NEEDS)


def strongest(modes) -> str | None:
    modes = [m for m in modes if m in RANK]
    return max(modes, key=RANK.__getitem__) if modes else None


def impact_of(mode: str, on_index: bool = False) -> set[str]:
    """Traffic classes that wait while ``mode`` is held.

    A lock on an *index* matters to the table's traffic too: the planner opens every index
    of a table with the same lock mode as the table itself, so ACCESS EXCLUSIVE on one index
    stalls practically every query on the table (this is how plain REINDEX blocks reads).
    """
    out: set[str] = set()
    if on_index:
        if mode == "AccessExclusiveLock":
            out |= {"read", "write"}
        return out
    if blocks_reads(mode):
        out.add("read")
    if blocks_writes(mode):
        out.add("write")
    return out


def explain(mode: str) -> dict:
    return {
        "mode": PRETTY[mode],
        "blocks_reads": blocks_reads(mode),
        "blocks_writes": blocks_writes(mode),
        "blocks_maintenance": blocks_maintenance(mode),
        "conflicts_with": [PRETTY[m] for m in MODES if conflicts(mode, m)],
    }
