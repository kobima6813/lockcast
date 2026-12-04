"""A4 union interval: engine [lo, hi] ∪ [F·exp(−h), F·exp(+h)].

`H` is frozen from dev leave-one-out. None means
the freeze has not been written yet; ranges stay at the engine interval.
"""
from __future__ import annotations
import math

# Frozen after the preregistration; do not edit by hand.
H: float | None = 0.48736426446749126
H_SOURCE = "frozen"


def interval(f: float, lo: float | None, hi: float | None, h: float | None = None) -> tuple[float, float]:
    h = H if h is None else h
    if f <= 0:
        return (lo if lo is not None else 0.0, hi if hi is not None else 0.0)
    if h is None:
        return (lo if lo is not None else f, hi if hi is not None else f)
    a, b = f * math.exp(-h), f * math.exp(h)
    if lo is None or hi is None:
        return a, b
    return min(lo, a), max(hi, b)


def expand_episodes(episodes, h: float | None = None) -> None:
    h = H if h is None else h
    if h is None:
        return
    for ep in episodes or []:
        lo, hi = interval(ep.seconds, getattr(ep, "lo", None), getattr(ep, "hi", None), h)
        ep.lo, ep.hi = lo, hi
