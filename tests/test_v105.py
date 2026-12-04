"""v0.10.5: raw-seconds clock, M5c pricing, M2 identity, TwinBuilder row completion."""
import math
from types import SimpleNamespace

from lockcast import __version__
from lockcast.clock import CLOCK, forecast_seconds, label_from_raw, truth_seconds
from lockcast.amsub import MIN_TWIN_ROWS, bytes_at_production, eligible_forms, within
from lockcast.idxsplit import parse_index, predict
from lockcast.twin import complete_fk_rows, rows_match
from lockcast.a4band import interval
from lockcast.engine import CheckReport
from lockcast.tune import Candidate


def test_version_is_0105():
    assert __version__ == "0.11.0"   # v0.10.6: F1-F4 (twin integrity, rehearsal budget, M2 growth cap, strict column)


def test_clock_prefers_raw_stall():
    row = {"stall_s": 3.362, "stall_s_prod": 3.362 * 1.35, "label": "dangerous", "label_raw": "dangerous"}
    assert CLOCK == "raw_host_seconds"
    assert truth_seconds(row) == 3.362
    assert forecast_seconds({"stall_s": 0.118}) == 0.118
    assert label_from_raw(row) == "dangerous"
    assert label_from_raw({"label": "safe"}) == "safe"


def test_check_report_declares_raw_clock():
    r = CheckReport(version="0.10.5", files=[], verdict="safe", twin={}, profile={},
                    warnings=[], elapsed_s=0.0, policy={})
    assert r.clock == "raw_host_seconds"
    assert r.to_dict()["clock"] == "raw_host_seconds"


def test_m2_identity_formula():
    assert abs(predict(2.0, 5.0, 1.0) - 6.0) < 1e-12
    assert predict(0.1, 0.0, 0.5) == 0.0


def test_parse_plain_index():
    info = parse_index("CREATE INDEX events_kind_ip ON public.events (kind, ip);")
    assert info["table"] == "public.events" and info["keys"] == ["kind", "ip"] and not info["unique"]
    assert parse_index("SELECT 1;") is None
    assert parse_index("CREATE INDEX CONCURRENTLY x ON t (a);") is None


def test_hash_eligibility_equality_only():
    c = Candidate(name="i", table="public.orders", keys=["id"], sources=set())
    eq = SimpleNamespace(eq=["id"], rng=[], order=[], group=[], minmax=[])
    rng = SimpleNamespace(eq=[], rng=["id"], order=[], group=[], minmax=[])
    both = SimpleNamespace(eq=["id"], rng=["id"], order=[], group=[], minmax=[])
    assert eligible_forms(c, [eq], None) == ["hash"]
    assert eligible_forms(c, [rng], None) == []
    assert eligible_forms(c, [both], None) == []
    c2 = Candidate(name="i", table="public.orders", keys=["a", "b"], sources=set())
    assert eligible_forms(c2, [eq], None) == []


def test_brin_eligibility_high_correlation_range():
    c = Candidate(name="i", table="public.events", keys=["created_at"], sources=set())
    rng = SimpleNamespace(eq=[], rng=["created_at"], order=[], group=[], minmax=[])
    assert eligible_forms(c, [rng], {"correlation": 0.99}) == ["brin"]
    assert eligible_forms(c, [rng], {"correlation": 0.5}) == []


def test_measured_row_pricing_is_bytes_per_row_times_prod():
    # hash B/row 26.85 at 100k twin rows, 20M prod → not L.json × width
    assert abs(bytes_at_production(2_685_000, 100_000, 20_000_000) - 26.85 * 20_000_000) < 1e-6
    assert MIN_TWIN_ROWS == 10_000
    assert within(10_200, 10_000) and not within(10_300, 10_000)


def test_ddl_emits_using_hash():
    c = Candidate(name="idx_orders_id", table="public.orders", keys=["id"], sources=set(), am="hash")
    assert "USING hash" in c.ddl()
    assert "USING hash" in c.ddl(concurrently=True)
    assert "USING" not in Candidate(name="i", table="t", keys=["a"], sources=set()).ddl()


def test_complete_fk_rows_adds_missing_parents_at_the_child_fraction():
    prof = {"tables": {
        "public.users": {"rows": 2_000_000, "constraints": [], "kind": "r"},
        "public.orders": {"rows": 20_000_000, "kind": "r",
                          "constraints": [{"type": "f", "ref_table": "public.users"}]},
    }}
    out = complete_fk_rows(prof, {"public.orders": 200_000})
    assert out["public.orders"] == 200_000
    assert out["public.users"] == 20_000  # 1% of 2M
    assert complete_fk_rows(prof, out) == out
    assert rows_match({"public.orders": 196_000}, {"public.orders": 200_000})
    assert not rows_match({"public.orders": 0}, {"public.orders": 200_000})


def test_a4_union_interval_widens_but_does_not_move_the_point():
    lo, hi = interval(1.0, 0.8, 1.2, h=math.log(1.3))
    assert abs(lo - 1 / 1.3) < 1e-12 and abs(hi - 1.3) < 1e-12
    # engine already wider on one side: keep the wider end
    lo, hi = interval(1.0, 0.5, 1.1, h=math.log(1.3))
    assert abs(lo - 0.5) < 1e-12 and abs(hi - 1.3) < 1e-12
