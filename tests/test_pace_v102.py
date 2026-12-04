"""v10.2 pace probe: a sustained outside slowdown is detected without truth, re-measured after back-off, and flagged."""
import json
from lockcast.pace import Pacer, PaceSample


def seq_probe(vals):
    it = iter(vals)
    return lambda: next(it)


def normal(n):
    return [PaceSample(0.010, 0.005) for _ in range(n)]


def test_on_pace_runs_once():
    p = Pacer(seq_probe(normal(20)), sleep=lambda s: None)
    p.warm(5)
    calls = []
    res, bad = p.run(lambda: calls.append(1) or "r")
    assert res == "r" and bad is None and len(calls) == 1 and not p.events


def test_sustained_slowdown_backs_off_then_recovers():
    slow = [PaceSample(0.010, 0.200)] * 2              # WAL probe 40x: disk stalled for the whole first run
    p = Pacer(seq_probe(normal(5) + slow + normal(4)), sleep=lambda s: waits.append(s))
    waits = []
    p.warm(5)
    calls = []
    res, bad = p.run(lambda: calls.append(1) or len(calls))
    assert bad is None and res == 2 and len(calls) == 2 and waits == [15.0]
    assert p.events[0]["pre"] == {"wal": 40.0}


def test_slowdown_outlasting_budget_is_kept_and_flagged():
    slow = [PaceSample(0.150, 0.005)] * 20             # CPU probe 15x on every try
    p = Pacer(seq_probe(normal(5) + slow), sleep=lambda s: None, wait_budget_s=50.0)
    p.warm(5)
    calls = []
    res, bad = p.run(lambda: calls.append(1) or len(calls))
    assert bad == {"cpu": 15.0}
    assert len(calls) == 3            # waits 15 + 30 fit the 50 s budget, the 60 s back-off does not


def test_history_baseline_survives_a_slow_start(tmp_path):
    """A case that starts inside the slow window still compares with the host's normal pace from earlier runs."""
    store = tmp_path / "pace.json"
    store.write_text(json.dumps({"cpu": [0.010] * 50, "wal": [0.005] * 50}))
    slow = [PaceSample(0.010, 0.100)] * 20
    p = Pacer(seq_probe(slow), store=str(store), sleep=lambda s: None, wait_budget_s=0.0)
    p.warm(5)                          # warm-up itself is slow: local best is 0.100
    assert abs(p.baseline("wal") - 0.005) < 1e-9
    res, bad = p.run(lambda: "r")
    assert bad == {"wal": 20.0}


def test_small_absolute_jitter_is_not_a_disturbance():
    jit = [PaceSample(0.002 * 3.5, 0.001)] * 2         # 3.5x but only +5 ms
    p = Pacer(seq_probe([PaceSample(0.002, 0.001)] * 5 + jit), sleep=lambda s: None)
    p.warm(5)
    assert p.run(lambda: "r")[1] is None


def test_probe_error_is_not_a_disturbance():
    p = Pacer(seq_probe(normal(5) + [None, None]), sleep=lambda s: None)
    p.warm(5)
    assert p.run(lambda: "r") == ("r", None)


def test_page_cache_read_probe_flags_eviction():
    """The v10.1 03:55 symptom: a cache-hot scan that suddenly reads from disk (64 MB host-bench scan > 120 s)."""
    norm = [PaceSample(0.010, 0.0015, 0.020)] * 5
    evicted = [PaceSample(0.011, 0.0016, 0.900)] * 2
    p = Pacer(seq_probe(norm + evicted), sleep=lambda s: None, wait_budget_s=0.0)
    p.warm(5)
    assert p.run(lambda: "r")[1] == {"seq": 45.0}
