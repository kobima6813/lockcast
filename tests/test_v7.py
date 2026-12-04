"""v7 unit tests: physics terms, JSON key shapes in the twin, tune JSON/covering candidates."""
import math

from lockcast.calib import physics_factor


def test_physics_off_is_identity():
    assert physics_factor({"index": True, "n_twin": 1e5, "n_prod": 2e6, "text_key": True}, 1.0, None)[0] == 1.0
    assert physics_factor({}, 1.0, {"s_text": 1.0})[0] == 1.0


def test_sort_factor_text_key():
    v = {"index": True, "n_twin": 1e5, "n_prod": 2e6, "text_key": True}
    f, notes = physics_factor(v, 1.0, {"s_text": 1.0, "s_fixed": 0.0})
    assert math.isclose(f, math.log(2e6) / math.log(1e5))
    assert physics_factor(dict(v, text_key=False), 1.0, {"s_text": 1.0, "s_fixed": 0.0})[0] == 1.0


def test_rewrite_floor():
    v = {"rewrote": ["public.events"], "wal": 3e9}
    assert physics_factor(v, 10.0, {"rewrite_bps": 150e6})[0] == 20.0
    assert physics_factor(v, 30.0, {"rewrite_bps": 150e6})[0] == 30.0


def test_partial_prop():
    v = {"index": True, "partial": True, "t0s": 0.02, "work_prod": 2e6, "work_twin": 1e5, "pred": 0.5}
    f, _ = physics_factor(v, 0.5, {"partial_prop": True})
    assert math.isclose(f, 0.4)


def test_tune_json_and_covering_candidates():
    from lockcast import tune
    prof = {"tables": {"public.events": {"rows": 6e6, "indexes": [], "columns": [
        {"name": "payload", "typname": "jsonb", "stats": {}}, {"name": "kind", "typname": "varchar", "stats": {"n_distinct": 10}}]},
        "public.order_items": {"rows": 2e7, "indexes": [], "columns": [
            {"name": "qty", "typname": "int4", "stats": {"n_distinct": 5}}, {"name": "product_id", "typname": "int8", "stats": {"n_distinct": -0.01}},
            {"name": "unit_cents", "typname": "int4", "stats": {"n_distinct": -0.5}}]}}}
    wl = ["SELECT * FROM events WHERE payload->>'path' = '/p/x'",
          "SELECT max(unit_cents) FROM order_items WHERE qty = 5 AND product_id < 253"]
    cs, _ = tune.candidates(prof, wl)
    ddls = [c.ddl() for c in cs]
    assert any("((payload ->> 'path'))" in d for d in ddls)
    assert any("(qty, unit_cents) INCLUDE (product_id)" in d for d in ddls)
    assert any("(product_id, qty) INCLUDE (unit_cents)" in d for d in ddls)


def test_json_shape_synth_expression():
    from lockcast.synth import TableSynth
    ts = TableSynth.__new__(TableSynth)
    ts.n = 1000
    js = {"sampled": 100, "shapes": [{"share": 0.97, "n": 97, "keys": [{"k": "path", "type": "string", "w": 35, "d": 97, "n": 97},
                                                                         {"k": "ms", "type": "number", "w": 3, "d": 20, "n": 97}]},
                                     {"share": 0.03, "n": 3, "keys": [{"k": "trace", "type": "string", "w": 4480, "d": 3, "n": 3}]}]}
    fn, how, pad, payload = ts._json_shape_expr(js, "jsonb", 11)
    sql = fn("i", lambda s: f"_lockcast.u(i, {s})")
    assert "'ms', " in sql and "'trace', _lockcast.ntxt(" in sql and sql.endswith("::jsonb")


def test_planner_settings_copied_and_scaled():
    from lockcast.twin import planner_settings
    prof = {"settings": {"random_page_cost": {"setting": "1.1", "unit": None},
                         "effective_cache_size": {"setting": "1048576", "unit": "8kB"},
                         "jit": {"setting": "on", "unit": None}, "jit_above_cost": {"setting": "100000", "unit": None},
                         "min_parallel_index_scan_size": {"setting": "64", "unit": "8kB"}}}
    s = planner_settings(prof, 0.05)
    assert "SET random_page_cost = 1.1" in s
    assert "SET effective_cache_size = '419424kB'" in s
    assert "SET jit = off" in s
    assert planner_settings({}, 0.05) == ["SET jit = off"]
