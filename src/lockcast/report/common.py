from __future__ import annotations

from ..engine import _bytes, _dur
from ..model import pretty_mode

VERDICT_WORD = {"safe": "SAFE", "borderline": "BORDERLINE", "dangerous": "DANGEROUS", "fails": "FAILS",
                "unverified": "UNVERIFIED"}
BLOCKS_WORD = {"read+write": "reads and writes", "write": "writes", "row-write": "writes to locked rows"}


def dur(s: float) -> str:
    return _dur(s)


def size(b: float) -> str:
    return _bytes(b)


def mode(m: str) -> str:
    return pretty_mode(m)


def headline(fr) -> str:
    """One sentence that says what happens if this file is run as it is."""
    if fr.verdict == "fails":
        return f"will not complete: {fr.error}"
    if getattr(fr, "risks", None):
        if any(r.category == "data-loss" for r in fr.risks):
            return "possible data loss regardless of lock duration. Review the flagged statements"
        if any(r.category not in ("application-compatibility", "update-advisory") for r in fr.risks):
            return "data safety could not be established. Review the flagged statements"
        if fr.verdict == "safe" and any(r.category == "update-advisory" for r in fr.risks):
            return "within the lock budget. Review UPDATE targets and values before deployment"
        if fr.verdict == "safe":
            return "within the lock budget. Review application compatibility before renaming"
    worst = [e for e in fr.episodes if e.seconds > 0]
    if fr.verdict == "dangerous" and worst:
        e = max(worst, key=lambda x: x.seconds + (x.wait["p90"] if x.wait else 0))
        q = e.wait["p90"] if e.wait else 0.0
        if q >= 0.0005:
            return (f"{BLOCKS_WORD[e.blocks]} on {e.table} wait about {dur(e.seconds + q)}: "
                    f"{dur(q)} queued behind running transactions (p90), then {dur(e.seconds)} "
                    f"while the lock is held (range {dur(e.lo)} to {dur(e.hi)})")
        return (f"{BLOCKS_WORD[e.blocks]} on {e.table} wait about {dur(e.seconds)} "
                f"(range {dur(e.lo)} to {dur(e.hi)})")
    if fr.verdict == "dangerous":
        f = next((x for x in fr.findings if x.level == "danger"), None)
        return f.message if f else "over budget"
    if worst:
        e = max(worst, key=lambda x: x.seconds)
        return f"longest stall about {dur(e.seconds)} ({BLOCKS_WORD[e.blocks]} on {e.table})"
    return "takes no lock that makes reads or writes wait"


def statement_locks(fc) -> str:
    """Strongest lock per existing table, as short text."""
    best = {}
    for lk in fc.locks:
        if not lk.get("new", True):
            continue
        cur = best.get(lk["table"])
        from ..locks import RANK
        if cur is None or RANK[lk["mode"]] > RANK[cur["mode"]] or (
                RANK[lk["mode"]] == RANK[cur["mode"]] and lk["object"] == lk["table"]):
            best[lk["table"]] = lk
    parts = []
    for table, lk in best.items():
        via = "" if lk["object"] == table else f" via {lk['object'].split('.', 1)[-1]}"
        parts.append(f"{mode(lk['mode'])} on {table.split('.', 1)[-1]}{via}")
    return "; ".join(parts) if parts else "none"
