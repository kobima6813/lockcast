"""v5 unit tests: calibration classes/factors, borderline band plumbing, tune candidate generation (dev data only)."""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from lockcast import calib

PROFILE = Path(__file__).resolve().parents[1] / "v5/run/shop.profile.json"


@pytest.mark.parametrize("sql,cls", [
    ("CREATE INDEX CONCURRENTLY i ON t (a)", "cic"),
    ("REINDEX INDEX CONCURRENTLY i", "cic"),
    ("CREATE INDEX i ON t (a)", "create_index"),
    ("create unique index u on t (lower(e))", "unique"),
    ("ALTER TABLE t ADD CONSTRAINT k UNIQUE (a)", "unique"),
    ("ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0)", "check"),
    ("ALTER TABLE t ALTER COLUMN a SET NOT NULL", "check"),
    ("ALTER TABLE t ADD CONSTRAINT f FOREIGN KEY (a) REFERENCES u (id)", "fk_validate"),
    ("ALTER TABLE t VALIDATE CONSTRAINT c", "fk_validate"),
    ("ALTER TABLE t ALTER COLUMN a TYPE bigint", "rewrite"),
    ("UPDATE t SET a = 1 WHERE b < 3", "dml"),
    ("VACUUM FULL t", "rebuild"),
    ("REFRESH MATERIALIZED VIEW m", "mv"),
    ("ALTER TABLE t RENAME COLUMN a TO b", "other"),
    ("", "other"),
])
def test_classify(sql, cls):
    assert calib.classify(sql) == cls


def test_factor_and_default():
    p = {"classes": {"create_index": {"a": math.log(1.5), "b": 0.5, "sigma": 0.2}, "_default": {"a": 0.0, "b": 0.0}}}
    k, s = calib.factor("create_index", 0.4, p)
    assert k == pytest.approx(1.5 * math.exp(0.2)) and s == 0.2
    assert calib.factor("dml", 0.9, p) == (1.0, None)
    assert calib.factor("x", 0.0, {}) == (1.0, None)


def test_overflow():
    prof = {"settings": {"shared_buffers": {"setting": "128", "unit": "8kB"}}, "tables": {"public.t": {"heap_bytes": 4 * 128 * 8192}}}
    assert calib.overflow(prof, "public.t") == pytest.approx(0.75)
    assert calib.overflow(prof, "public.missing") == 0.0


def test_apply_in_place(monkeypatch, tmp_path):
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"classes": {"create_index": {"a": math.log(2.0), "b": 0.0, "sigma": 0.3}}}))
    monkeypatch.setenv("LOCKCAST_CALIB_FILE", str(f))
    monkeypatch.delenv("LOCKCAST_CALIB", raising=False)
    monkeypatch.setattr(calib, "_cache", None)
    fc = SimpleNamespace(sql="CREATE INDEX i ON t (a)", seconds=1.0, lo=0.9, hi=1.1, error=None, tuples_prod={"public.t": {"read": 10}})
    calib.apply([fc], {"settings": {}, "tables": {}})
    assert fc.raw_seconds == 1.0 and fc.seconds == pytest.approx(2.0) and fc.calib_k == pytest.approx(2.0)
    assert fc.lo == pytest.approx(2.0 * math.exp(-calib.Z90 * 0.3)) and fc.hi > 2.0
    monkeypatch.setenv("LOCKCAST_CALIB", "off")
    monkeypatch.setattr(calib, "_cache", None)
    fc2 = SimpleNamespace(sql="CREATE INDEX i ON t (a)", seconds=1.0, lo=0.9, hi=1.1, error=None, tuples_prod={})
    calib.apply([fc2], None)
    assert fc2.seconds == 1.0 and fc2.calib_k == 1.0


def test_borderline_word_maps():
    from lockcast.report import common
    src = Path(common.__file__).read_text()
    assert "borderline" in src


@pytest.mark.skipif(not PROFILE.exists(), reason="dev profile not present")
def test_tune_candidates_dev():
    from lockcast import tune
    prof = json.loads(PROFILE.read_text())
    wl = tune.parse_workload("SELECT id FROM orders WHERE user_id = 5 AND status = 'paid' ORDER BY created_at DESC LIMIT 10;\n"
                             "SELECT * FROM users WHERE lower(email) = 'a@b.c';\n"
                             "SELECT * FROM orders WHERE user_id = 7;")
    cands, uses = tune.candidates(prof, wl)
    ddls = [c.ddl(concurrently=True) for c in cands]
    assert all(d.startswith("CREATE INDEX CONCURRENTLY") for d in ddls)
    assert any("lower(email)" in d for d in ddls)
    assert any("created_at" in d and "user_id" in d for d in ddls)
    # orders(user_id) already exists as a plain index: no single-column duplicate
    assert not any(c.table.endswith("orders") and list(c.keys) == ["user_id"] and not c.where for c in cands)


# ---- v5 additions after the dev runs (bloat-aware padding, robust host probe, tune parsing)

def test_live_row_bytes_and_bloat_cap():
    from lockcast.twin import BLOAT_CAP, live_row_bytes
    t = {"columns": [{"stats": {"avg_width": 8, "null_frac": 0.0}}, {"stats": {"avg_width": 20, "null_frac": 0.5}}]}
    assert live_row_bytes(t) == pytest.approx(28 + 8 + 10)
    assert live_row_bytes({"columns": [{"stats": {}}]}) is None
    assert 1.15 < BLOAT_CAP < 1.5


def test_probe_min_aggregation():
    from lockcast import hostbench

    class C:
        def __init__(self):
            self.n = 0

        def execute(self, sql):
            self.n += 1

    import time as _t
    seq = iter([0.0, 0.5, 1.0, 1.1, 2.0, 2.9])     # durations 0.5, 0.1, 0.9
    orig = _t.perf_counter
    try:
        hostbench.time.perf_counter = lambda: next(seq)
        assert hostbench._time(C(), "select 1", n=3, agg="min") == pytest.approx(0.1)
    finally:
        hostbench.time.perf_counter = orig


@pytest.mark.skipif(not PROFILE.exists(), reason="dev profile not present")
def test_tune_candidates_group_in_null_join():
    from lockcast.tune import candidates
    prof = json.loads(PROFILE.read_text())
    wl = ["SELECT status, count(*) FROM orders GROUP BY status",
          "SELECT * FROM orders WHERE shipping_country IS NULL AND status IN ('paid','shipped') LIMIT 5",
          "SELECT o.id FROM orders o JOIN order_items i ON i.order_id = o.id WHERE i.product_id = 5",
          "SELECT * FROM users WHERE lower(email) = 'a@b'"]
    cands, uses = candidates(prof, wl)
    ddl = [c.ddl() for c in cands]
    assert any("orders (status)" in d for d in ddl)
    assert any("WHERE shipping_country IS NULL" in d for d in ddl)
    assert any("order_items (product_id, order_id)" in d for d in ddl)
    assert any("lower(email)" in d for d in ddl)
    assert all(c.ddl(concurrently=True).startswith("CREATE INDEX CONCURRENTLY") for c in cands)
