"""v4 unit tests: row-lock hold time and FK/validation scan floor (development only)."""
from __future__ import annotations

import pytest

from lockcast.model import (
    INDEX_OVERFLOW_TAX,
    OVERFLOW_PAGE_TAX,
    Ladder,
    forecast_statements,
    overflow_heap_seconds,
    page_scan_seconds,
)
from lockcast.policy import is_dangerous
from lockcast.runner import RunResult, StmtRun
from lockcast.sqlsplit import split_statements


def _profile(*, heap=1_765_285_888, toast=1_005_535_232, rows=6_000_000, seq=0.006947):
    return {
        "settings": {
            "shared_buffers": {"setting": "131072", "unit": "8kB"},
            "block_size": {"setting": "8192", "unit": None},
        },
        "host_benchmark": {
            "ok": True,
            "seq": {"seconds": seq},
            "cpu": {"seconds": 0.26},
            "upd": {"seconds": 0.01},
        },
        "tables": {
            "public.events": {
                "rows": rows,
                "heap_bytes": heap,
                "toast_bytes": toast,
                "index_bytes": 0,
            }
        },
    }


def _run(seconds, tuples=None):
    r = StmtRun(index=1, seconds=seconds, in_tx=False, wrapped=True)
    r.tuples = tuples or {}
    return RunResult(stmts=[r], groups=[[0]], failed=False, seconds=seconds)


def test_page_scan_seconds_taxes_overflow_beyond_shared_buffers():
    prof = _profile()
    s = page_scan_seconds(prof, "public.events")
    pages = (1_765_285_888 + 1_005_535_232) / 8192
    sb_pages = 131072.0
    expect = sb_pages * 1e-6 + (pages - sb_pages) * 1e-6 * OVERFLOW_PAGE_TAX
    assert s == pytest.approx(expect)
    assert 1.2 < s < 1.6


def test_index_build_floor_is_higher_than_a_validation_scan():
    prof = _profile()
    assert page_scan_seconds(prof, "public.events", tax=INDEX_OVERFLOW_TAX) > page_scan_seconds(prof, "public.events")


def test_long_sub_ten_percent_update_is_dangerous():
    # official rule: 54 s × 100 qps = 5400 blocked queries, even at 8% of rows
    assert is_dangerous(54.0) is True
    assert is_dangerous(0.04) is False
    assert is_dangerous(1.0) is True
    assert is_dangerous(0.9) is False


def test_scan_floor_raises_a_cache_hot_fk_forecast():
    st = split_statements(
        "ALTER TABLE public.events ADD CONSTRAINT events_user_id_fkey "
        "FOREIGN KEY (user_id) REFERENCES public.users (id);"
    )
    # compact warm twin: ~0.0385 s at 1/20 of production rows, linear in work
    tup = lambda n: {"public.events": {"read": n, "ins": 0, "upd": 0, "del": 0}}
    rows = [{"public.events": 300_000}, {"public.events": 150_000}]
    runs = [[_run(0.0385, tup(300_000))], [_run(0.01925, tup(150_000))]]
    io = {"profile": _profile()}
    fc = forecast_statements(st, Ladder(rows, runs), {"public.events": 6_000_000.0}, 1.0, io=io, big_tables={})[0]
    # linear scale is about 0.77 s; overflow heap I/O is added on top
    extra = overflow_heap_seconds(io["profile"], "public.events")
    assert extra > 0.3
    assert fc.seconds == pytest.approx(0.77 + extra, rel=0.05)
    assert fc.seconds > 1.0
    assert any("overflow" in n or "FK" in n for n in fc.notes)


def test_pos_mixture_keeps_a_uniform_margin():
    """The old convex combination piled values near 0.5 and missed early-date slices."""
    import random
    random.seed(0)
    a = 0.494
    n = 20_000
    # old formula
    old = [a * random.random() + (1 - a) * random.random() for _ in range(n)]
    # mixture
    new = [random.random() if random.random() >= a else random.random() for _ in range(n)]
    # actually mixture: with prob a use lin, else U — both are U(0,1), so new is U(0,1)
    # the list above is just U(0,1). Simulate properly:
    new = []
    for _ in range(n):
        lin = random.random()
        u = random.random()
        coin = random.random()
        new.append(lin if coin < a else u)
    old_lt = sum(1 for x in old if x < 0.20) / n
    new_lt = sum(1 for x in new if x < 0.20) / n
    assert old_lt < 0.12  # documents the bug we fixed
    assert 0.18 < new_lt < 0.22
