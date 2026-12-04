"""v10.1: Observer open-segment fix and the episode-composition guard (no database needed)."""
from lockcast.runner import Observer
from lockcast.engine import Engine
from lockcast.model import Episode


def _obs(changes):
    o = Observer.__new__(Observer)
    o.changes = changes
    return o


S = (1, "ShareLock", True)
A = (2, "AccessShareLock", True)


def test_open_segment_ends_at_statement_end():
    # lockto_2 shape: ShareLock seen at +1.7 ms, lock set changes at +5.3 ms, still held when the statement returns
    o = _obs([(-0.01, frozenset({A})), (0.0017, frozenset({A, S})), (0.0053, frozenset({S}))])
    secs, first = o.presence(0.0, 0.1282)[S]
    assert abs(secs - (0.1282 - 0.0017)) < 1e-9 and first == 0.0017
    assert abs(o.held(0.0, 0.1282)[S] - secs) < 1e-12


def test_closed_segments_unchanged():
    o = _obs([(0.0, frozenset({S})), (0.05, frozenset()), (0.2, frozenset())])
    assert abs(o.held(0.0, 0.1)[S] - 0.05) < 1e-12


class _F:
    def __init__(self, index, seconds, locks):
        self.index, self.seconds, self.locks = index, seconds, locks


class _R:
    def __init__(self, eps, sts):
        self.episodes, self.statements, self.findings, self.verdict = eps, sts, [], "safe"


def _ep(sec):
    return Episode(table="public.events", blocks="write", mode="ShareLock", via="", first_stmt=2, last_stmt=2,
                   seconds=sec, lo=sec / 2, hi=sec * 2, twin_seconds=0.0)


LK = [{"table": "public.events", "object": "public.events", "kind": "r", "mode": "ShareLock", "at_end": True,
       "new": True, "held_fraction": 0.05}]


def test_guard_fires_on_lockto2_shape():
    r = _R([_ep(0.118)], [_F(1, 0.0, []), _F(2, 2.378, LK)])
    Engine._composition_guard(r)
    assert r.verdict == "borderline" and r.findings[0].code == "episode-composition"


def test_guard_quiet_when_consistent():
    r = _R([_ep(2.30)], [_F(2, 2.378, LK)])
    Engine._composition_guard(r)
    assert r.verdict == "safe" and not r.findings


def test_guard_ignores_short_in_statement_lock():
    # REINDEX CONCURRENTLY shape: AccessExclusive only for the swap, released before the statement ends
    lk = [dict(LK[0], mode="AccessExclusiveLock", at_end=False)]
    r = _R([_ep(0.04)], [_F(2, 8.2, lk)])
    Engine._composition_guard(r)
    assert r.verdict == "safe" and not r.findings


def test_disturbed_repeats_dropped():
    from lockcast.model import _robust_secs, _undisturbed
    # v9h_ec_users_lock_timeout_index shape: two of three largest-twin runs hit a ~238 s outside stall
    v, dist = _robust_secs([238.4, 0.0257, 241.0])
    assert dist and abs(v - 0.0257) < 1e-12
    # ordinary noise is untouched
    assert _robust_secs([0.025, 0.028, 0.031]) == (0.028, False)
    # millisecond statements are left to the noise floor
    assert _undisturbed([0.0001, 0.0009]) == [0.0001, 0.0009]


def test_lock_timeout_does_not_cap_hold():
    # lock_timeout limits only the wait to ACQUIRE a lock; a CREATE INDEX holding ShareLock runs to completion
    # (v10 lockto_2: lock_timeout 1 s, measured write stall 3.4 s). The episode must not be capped at lock_timeout.
    r = _R([_ep(2.30)], [_F(2, 2.378, LK)])
    r.episodes[0].lock_timeout = "1s"
    Engine._composition_guard(r)
    assert r.episodes[0].seconds == 2.30 and r.verdict == "safe"
