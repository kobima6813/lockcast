"""90% interval for a quantile of a sampled wait curve (bootstrap)."""
from __future__ import annotations

import random


def quantile(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(p * len(s)))]


def bootstrap_quantile_interval(xs: list[float], p: float = 0.90, level: float = 0.90,
                                n_boot: int = 2000, seed: int = 1) -> dict:
    """Return {point, lo, hi, n, p, level} for the p-quantile of xs."""
    if not xs:
        return {"point": 0.0, "lo": 0.0, "hi": 0.0, "n": 0, "p": p, "level": level}
    point = quantile(xs, p)
    rnd = random.Random(seed)
    n = len(xs)
    boots = []
    for _ in range(n_boot):
        sample = [xs[rnd.randrange(n)] for _ in range(n)]
        boots.append(quantile(sample, p))
    boots.sort()
    alpha = (1.0 - level) / 2.0
    lo = boots[min(n_boot - 1, int(alpha * n_boot))]
    hi = boots[min(n_boot - 1, int((1.0 - alpha) * n_boot))]
    return {"point": point, "lo": lo, "hi": hi, "n": n, "p": p, "level": level, "n_boot": n_boot}
