"""v9 unit tests: full-size rehearsal replacement, robust host benchmark merge, row-write re-measure band."""
from types import SimpleNamespace as NS

from lockcast import hostbench
from lockcast.engine import Engine


def _engine(sf=1.0):
    e = Engine.__new__(Engine)
    e.opt = NS(speed_factor=sf)
    e.prod_rows = {"public.users": 2_000_000.0, "public.orders": 20_000_000.0}
    return e


def _fc(index, tables, seconds=0.5, scaling="linear", cls="create_index"):
    return NS(index=index, error=None, tuples_prod={t: {} for t in tables}, seconds=seconds, lo=0.3, hi=0.8,
              scaling=scaling, calib_class=cls, probe={}, notes=[])


def _runs(per_stmt):
    return [[NS(failed=False, stmts=[NS(index=i, seconds=s) for i, s in per_stmt])]]


def test_full_rehearsal_replaces_forecast_of_rehearsed_table():
    e = _engine()
    full = {"rows": {"public.users": 1_000_000}, "touched": ["public.users"], "fraction": 0.5,
            "runs": _runs([(1, 0.6)]) * 3, "k": {"create_index": 1.1}, "sigma": 0.1}
    fc = _fc(1, ["public.users"])
    e._apply_full(0, [fc], full)
    assert abs(fc.seconds - 0.6 * 2.0 * 1.1) < 1e-9          # median x growth (2M/1M) x class factor
    assert fc.probe["full"]["twin_forecast_s"] == 0.5
    assert fc.lo < fc.seconds < fc.hi


def test_full_rehearsal_leaves_unrehearsed_big_table_alone():
    e = _engine()
    full = {"rows": {"public.users": 2_000_000, "public.orders": 1000}, "touched": ["public.users"], "fraction": 1.0,
            "runs": _runs([(1, 0.9)]), "k": {}, "sigma": 0.1}
    fc = _fc(1, ["public.orders"])
    e._apply_full(0, [fc], full)
    assert fc.seconds == 0.5 and not fc.probe


def test_full_rehearsal_constant_statement_not_scaled():
    e = _engine(sf=1.0)
    full = {"rows": {"public.users": 1_000_000}, "touched": ["public.users"], "fraction": 0.5,
            "runs": _runs([(2, 0.92)]), "k": {}, "sigma": 0.1}
    fc = _fc(2, [], scaling="constant", cls="other")
    e._apply_full(0, [fc], full)
    assert abs(fc.seconds - 0.92) < 1e-9


def test_robust_bench_keeps_fastest_round(monkeypatch):
    seq = iter([{"ok": True, "cpu": {"seconds": 0.30}, "seq": {"seconds": 0.010}, "upd": {"seconds": 0.009}},
                {"ok": True, "cpu": {"seconds": 0.22}, "seq": {"seconds": 0.006}, "upd": {"seconds": 0.012}},
                {"ok": False}])
    monkeypatch.setattr(hostbench, "run_probes", lambda *a, **k: next(seq))
    monkeypatch.setattr(hostbench.time, "sleep", lambda *_: None)
    b = hostbench.run_probes_robust("x", rounds=3)
    assert b["cpu"]["seconds"] == 0.22 and b["seq"]["seconds"] == 0.006 and b["upd"]["seconds"] == 0.009


def test_robust_cpu_only_merge_does_not_require_seq_upd(monkeypatch):
    seq = iter([{"ok": True, "probes": "cpu", "cpu": {"seconds": 0.30}},
                {"ok": True, "probes": "cpu", "cpu": {"seconds": 0.22}},
                {"ok": False}])
    monkeypatch.setattr(hostbench, "run_cpu_probes", lambda *a, **k: next(seq))
    monkeypatch.setattr(hostbench.time, "sleep", lambda *_: None)
    b = hostbench.run_probes_robust("x", rounds=3, temp_tables=False)
    assert b["cpu"]["seconds"] == 0.22
    assert "seq" not in b and "upd" not in b


def test_in_band_rowwrite_flag():
    e = _engine()
    e.opt = NS(policy=NS(budget_for=lambda ep: 1.0))
    rep = NS(verdict="safe", episodes=[NS(blocks="row-write", seconds=0.9)])
    assert not e._in_band([rep], 0.8)
    assert e._in_band([rep], 0.8, rowwrite=True)
    assert e._in_band([rep], 0.0, {"band_lo": 0.4, "band_hi": 2.5}, rowwrite=True)
