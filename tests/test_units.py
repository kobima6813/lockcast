"""Unit tests that need no database."""
import math

import pytest

from lockcast import locks
from lockcast.model import (Ladder, _fit_line, attach_queue_forecast, build_episodes, forecast_statements,
                            parse_timeout_ms)
from lockcast.runner import LockObs, RunResult, StmtRun, resolve_tx_mode
from lockcast.sqlsplit import declared_tx_mode, extract_up, split_statements


# ---- lock modes -----------------------------------------------------------------------------

def test_conflict_matrix_matches_the_manual():
    assert locks.conflicts("AccessExclusiveLock", "AccessShareLock")
    assert not locks.conflicts("ShareLock", "AccessShareLock")
    assert locks.conflicts("ShareLock", "RowExclusiveLock")
    assert not locks.conflicts("ShareUpdateExclusiveLock", "RowExclusiveLock")
    assert locks.conflicts("ShareUpdateExclusiveLock", "ShareUpdateExclusiveLock")
    assert locks.conflicts("ExclusiveLock", "RowShareLock") and not locks.conflicts("ExclusiveLock", "AccessShareLock")
    # the matrix is symmetric
    for a in locks.MODES:
        for b in locks.MODES:
            assert locks.conflicts(a, b) == locks.conflicts(b, a)


def test_impact_of_table_and_index_locks():
    assert locks.impact_of("AccessExclusiveLock") == {"read", "write"}
    assert locks.impact_of("ShareLock") == {"write"}
    assert locks.impact_of("ShareRowExclusiveLock") == {"write"}
    assert locks.impact_of("ShareUpdateExclusiveLock") == set()
    assert locks.impact_of("RowExclusiveLock") == set()
    # an exclusively locked index stalls the whole table (the planner opens every index)
    assert locks.impact_of("AccessExclusiveLock", on_index=True) == {"read", "write"}
    assert locks.impact_of("RowExclusiveLock", on_index=True) == set()


# ---- splitting ------------------------------------------------------------------------------

def test_split_handles_strings_comments_and_dollar_quotes():
    sql = """-- a; comment
    CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1; $$;
    UPDATE t SET x = 'a;b' /* c; */ WHERE y = 2;
    DO $body$ BEGIN PERFORM 1; END $body$;"""
    sts = split_statements(sql)
    assert [s.kind for s in sts] == ["CreateFunctionStmt", "UpdateStmt", "DoStmt"]
    assert sts[1].line == 3 and "a;b" in sts[1].sql


def test_split_marks_transaction_control_and_non_transactional_statements():
    sts = split_statements("""BEGIN; CREATE INDEX CONCURRENTLY i ON t (a); VACUUM t; REINDEX (CONCURRENTLY) TABLE t;
                              DROP INDEX CONCURRENTLY i; ALTER TABLE t ADD COLUMN a int; COMMIT; START TRANSACTION; ROLLBACK;""")
    assert [s.tx for s in sts] == ["begin", "", "", "", "", "", "end", "begin", "end"]
    assert [s.no_tx for s in sts] == [False, True, True, True, True, False, False, False, False]


def test_psql_meta_commands_are_ignored_and_lines_kept():
    sts = split_statements("\\set ON_ERROR_STOP on\n\nSELECT 1;\n\\echo hi\nSELECT 2;")
    assert [(s.line, s.sql) for s in sts] == [(3, "SELECT 1"), (5, "SELECT 2")]


def test_up_section_of_goose_and_dbmate_files():
    goose = "-- +goose Up\nCREATE TABLE a (id int);\n-- +goose Down\nDROP TABLE a;\n"
    assert [s.sql for s in split_statements(goose)] == ["CREATE TABLE a (id int)"]
    dbmate = "-- migrate:up transaction:false\nCREATE INDEX CONCURRENTLY i ON a (id);\n-- migrate:down\nDROP INDEX i;\n"
    sts = split_statements(dbmate)
    assert len(sts) == 1 and sts[0].line == 2
    assert declared_tx_mode(dbmate) == "none"
    assert extract_up("SELECT 1;") == "SELECT 1;"


def test_tx_mode_resolution():
    plain = split_statements("ALTER TABLE t ADD COLUMN a int; UPDATE t SET a = 1;")
    assert resolve_tx_mode(plain, "auto", None) == "file"          # what migration runners do by default
    assert resolve_tx_mode(plain, "statement", None) == "statement"
    assert resolve_tx_mode(plain, "auto", "none") == "statement"
    cic = split_statements("CREATE INDEX CONCURRENTLY i ON t (a);")
    assert resolve_tx_mode(cic, "auto", None) == "statement"       # it could not run in a transaction anyway
    explicit = split_statements("BEGIN; SELECT 1; COMMIT;")
    assert resolve_tx_mode(explicit, "statement", None) == "written"


def test_parse_error_is_reported_not_raised():
    sts = split_statements("ALTER TABLE t ADD COLUMN;")
    assert sts[0].parse_error


# ---- model ----------------------------------------------------------------------------------

def test_fit_line_is_nonnegative():
    a, b = _fit_line([1, 2, 4], [1.0, 2.0, 4.0])
    assert abs(a) < 1e-9 and abs(b - 1) < 1e-9
    a, b = _fit_line([1, 2, 4], [5.0, 5.0, 5.0])
    assert b == 0 and a == 5
    a, b = _fit_line([1, 2, 4], [3.0, 2.0, 1.0])       # noise that slopes down is treated as flat
    assert b == 0
    a, b = _fit_line([10, 20, 40], [0.9, 2.1, 4.0])    # negative intercept is clipped
    assert a == 0 and b > 0


def _stmt(sql):
    return split_statements(sql)[0]


def _run(seconds, tuples=None, locks_=(), in_tx=False, wal=0):
    r = StmtRun(index=1, seconds=seconds, in_tx=in_tx, wrapped=not in_tx)
    r.tuples = tuples or {}
    r.locks = list(locks_)
    r.wal_bytes = wal
    return RunResult(stmts=[r], groups=[[0]], failed=False, seconds=seconds)


def _lock(table, mode, kind="r", obj=None, held=None, at_end=True):
    return LockObs(table=table, obj=obj or table, kind=kind, mode=mode, held_s=held if held is not None else 1.0,
                   at_end=at_end)


def test_full_scan_is_extrapolated_linearly_along_the_table_size():
    st = [_stmt("CREATE INDEX i ON public.t (a)")]
    rows = [{"public.t": 1000}, {"public.t": 500}, {"public.t": 250}]
    runs = [[_run(1.0, {"public.t": {"read": 1000, "ins": 0, "upd": 0, "del": 0}}, [_lock("public.t", "ShareLock")], wal=1000)],
            [_run(0.5, {"public.t": {"read": 500, "ins": 0, "upd": 0, "del": 0}}, [_lock("public.t", "ShareLock")], wal=500)],
            [_run(0.25, {"public.t": {"read": 250, "ins": 0, "upd": 0, "del": 0}}, [_lock("public.t", "ShareLock")], wal=250)]]
    fc = forecast_statements(st, Ladder(rows, runs), {"public.t": 100_000.0})[0]
    assert fc.scaling == "linear"
    assert math.isclose(fc.seconds, 100.0, rel_tol=0.01)
    assert math.isclose(fc.growth, 100.0, rel_tol=0.01)
    assert fc.lo < fc.seconds < fc.hi
    assert math.isclose(fc.wal_bytes, 100_000, rel_tol=0.01)


def test_catalog_only_statement_stays_constant_whatever_the_timing_noise():
    st = [_stmt("ALTER TABLE public.t ADD COLUMN b int")]
    rows = [{"public.t": 1000}, {"public.t": 500}, {"public.t": 250}]
    runs = [[_run(0.004, {}, [_lock("public.t", "AccessExclusiveLock")])],
            [_run(0.002, {}, [_lock("public.t", "AccessExclusiveLock")])],
            [_run(0.001, {}, [_lock("public.t", "AccessExclusiveLock")])]]
    fc = forecast_statements(st, Ladder(rows, runs), {"public.t": 1e9})[0]
    assert fc.scaling == "constant" and fc.seconds == pytest.approx(0.004)


def test_a_fixed_number_of_touched_rows_is_not_scaled_up():
    st = [_stmt("UPDATE public.t SET a = 1 WHERE id <= 100")]
    rows = [{"public.t": 1000}, {"public.t": 500}, {"public.t": 250}]
    tup = {"public.t": {"read": 100, "ins": 0, "upd": 100, "del": 0}}
    runs = [[_run(0.01, tup)], [_run(0.01, tup)], [_run(0.01, tup)]]
    fc = forecast_statements(st, Ladder(rows, runs), {"public.t": 1e8})[0]
    assert fc.seconds == pytest.approx(0.01)
    assert fc.tuples_prod["public.t"]["locked_rows"] == pytest.approx(100)


def test_table_kept_whole_is_reported_as_measured():
    st = [_stmt("CREATE INDEX i ON public.small (a)")]
    rows = [{"public.small": 800}, {"public.small": 400}]
    runs = [[_run(0.02, {"public.small": {"read": 800, "ins": 0, "upd": 0, "del": 0}})],
            [_run(0.01, {"public.small": {"read": 400, "ins": 0, "upd": 0, "del": 0}})]]
    fc = forecast_statements(st, Ladder(rows, runs), {"public.small": 800.0})[0]
    assert fc.scaling == "measured" and fc.seconds == pytest.approx(0.02)


class _FC:
    def __init__(self, index, seconds, locks_=(), tuples=None, lock_timeout="0"):
        self.index, self.seconds, self.lo, self.hi, self.twin_seconds = index, seconds, seconds * 0.8, seconds * 1.2, seconds / 10
        self.transactions = 1
        self.locks, self.tuples_prod, self.lock_timeout = list(locks_), tuples or {}, lock_timeout


def _lk(table, mode, kind="r", obj=None, at_end=True, frac=1.0):
    return {"table": table, "object": obj or table, "kind": kind, "mode": mode, "at_end": at_end, "new": True,
            "held_fraction": frac}


def test_lock_is_held_until_the_transaction_ends():
    fcs = [_FC(1, 0.001, [_lk("public.t", "AccessExclusiveLock")]), _FC(2, 30.0, [])]
    one_tx = build_episodes(fcs, [[0, 1]], {"public.t": 1e6}, {"public.t"})
    assert len(one_tx) == 1 and one_tx[0].blocks == "read+write"
    assert one_tx[0].seconds == pytest.approx(30.001) and (one_tx[0].first_stmt, one_tx[0].last_stmt) == (1, 2)
    separate = build_episodes(fcs, [[0], [1]], {"public.t": 1e6}, {"public.t"})
    assert separate[0].seconds == pytest.approx(0.001)


def test_locks_on_tables_the_migration_created_are_ignored():
    fcs = [_FC(1, 5.0, [_lk("public.new_table", "AccessExclusiveLock"), _lk("public.t", "AccessShareLock")])]
    assert build_episodes(fcs, [[0]], {"public.t": 1e6}, {"public.t"}) == []


def test_write_then_read_blocking_gives_two_episodes():
    fcs = [_FC(1, 2.0, [_lk("public.t", "ShareLock")]), _FC(2, 3.0, [_lk("public.t", "AccessExclusiveLock")])]
    eps = sorted(build_episodes(fcs, [[0, 1]], {"public.t": 1e6}, {"public.t"}), key=lambda e: e.first_stmt)
    assert [(e.blocks, e.seconds) for e in eps] == [("write", pytest.approx(5.0)), ("read+write", pytest.approx(3.0))]


def test_index_lock_stalls_the_table():
    fcs = [_FC(1, 4.0, [_lk("public.t", "ShareLock"), _lk("public.t", "AccessExclusiveLock", kind="i", obj="public.t_idx")])]
    eps = build_episodes(fcs, [[0]], {"public.t": 1e6}, {"public.t"})
    assert eps[0].blocks == "read+write" and eps[0].via == "public.t_idx"


def test_row_locks_report_the_hold_time_even_under_ten_percent():
    # Danger is duration × blocked traffic, not a fixed 10% fraction. A 10 s UPDATE
    # that touches half the table (or 8% of it) still holds those row locks for 10 s.
    big = [_FC(1, 10.0, [], {"public.t": {"read": 0, "written": 5e5, "locked_rows": 5e5, "fixed": False}})]
    ep = build_episodes(big, [[0]], {"public.t": 1e6}, {"public.t"}, rowlock_fraction=0.10)[0]
    assert ep.blocks == "row-write" and ep.rows_fraction == pytest.approx(0.5)
    assert ep.seconds == pytest.approx(10.0)
    small = [_FC(1, 10.0, [], {"public.t": {"read": 0, "written": 100, "locked_rows": 100, "fixed": False}})]
    assert build_episodes(small, [[0]], {"public.t": 1e6}, {"public.t"})[0].seconds == pytest.approx(10.0)
    slice8 = [_FC(1, 54.0, [], {"public.t": {"read": 0, "written": 8e4, "locked_rows": 8e4, "fixed": False}})]
    ep8 = build_episodes(slice8, [[0]], {"public.t": 1e6}, {"public.t"})[0]
    assert ep8.rows_fraction == pytest.approx(0.08) and ep8.seconds == pytest.approx(54.0)


def test_queue_forecast_is_capped_by_lock_timeout():
    fcs = [_FC(1, 0.01, [_lk("public.t", "AccessExclusiveLock")], lock_timeout="2s")]
    eps = build_episodes(fcs, [[0]], {"public.t": 1e6}, {"public.t"})
    wl = {"tables": {"public.t": {"lock_wait_seconds": {"exclusive": {
        "p50": 0.0, "p90": 8.0, "p99": 20.0, "max": 25.0, "busy_fraction": 0.3, "samples": 100,
        "curve": [0.0] * 70 + [5.0] * 20 + [20.0] * 10}}}}}
    attach_queue_forecast(eps, wl)
    assert eps[0].wait["p90"] == 2.0 and eps[0].wait["p_timeout"] == pytest.approx(0.3)


def test_timeout_parsing():
    assert parse_timeout_ms("0") == 0
    assert parse_timeout_ms("5s") == 5000
    assert parse_timeout_ms("250ms") == 250
    assert parse_timeout_ms("1min") == 60000


def test_do_block_that_commits_and_call_cannot_be_wrapped():
    sts = split_statements("DO $$ BEGIN UPDATE t SET a = 1; COMMIT; END $$; DO $$ BEGIN PERFORM 1; END $$; CALL p();")
    assert [s.no_tx for s in sts] == [True, False, True]


def test_batched_loop_holds_one_batch_of_row_locks():
    fc = _FC(1, 100.0, [], {"public.t": {"read": 0, "written": 1e6, "locked_rows": 1e6, "fixed": False}})
    fc.transactions = 100
    ep = build_episodes([fc], [[0]], {"public.t": 1e6}, {"public.t"}, rowlock_fraction=0.10)[0]
    # one batch is 1% of the table and is held for 100s / 100 commits = 1 s
    assert ep.rows_fraction == pytest.approx(0.01) and ep.seconds == pytest.approx(1.0)


def test_lock_that_only_keeps_writers_off_a_materialized_view_stalls_nobody():
    fcs = [_FC(1, 9.0, [_lk("public.mv", "ExclusiveLock", kind="m")])]
    assert build_episodes(fcs, [[0]], {"public.mv": 1e4}, {"public.mv"}) == []
    fcs = [_FC(1, 9.0, [_lk("public.mv", "AccessExclusiveLock", kind="m")])]
    assert build_episodes(fcs, [[0]], {"public.mv": 1e4}, {"public.mv"})[0].blocks == "read+write"
