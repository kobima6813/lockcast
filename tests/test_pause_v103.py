"""v10.3+pause: lockcast's own batched rewrite pauses >= 0.1 s between batches, so it is not one continuous stall."""
from types import SimpleNamespace as NS

from lockcast import rewrite
from lockcast.model import back_to_back, build_episodes, loop_pause_s


def test_rewrite_loop_has_pause_and_is_not_back_to_back():
    assert rewrite.BATCH_PAUSE_S >= 0.1
    src = open(rewrite.__file__).read()
    assert "PERFORM pg_sleep({BATCH_PAUSE_S})" in src


def test_pause_detected_and_subtracted():
    sql = ("DO $lockcast$ DECLARE _lc_lo bigint; _lc_hi bigint; _lc_step bigint := 10000; BEGIN "
           "WHILE _lc_lo <= _lc_hi LOOP UPDATE t SET a = 1 WHERE id >= _lc_lo AND id < _lc_lo + _lc_step; "
           "COMMIT; PERFORM pg_sleep(0.1); _lc_lo := _lc_lo + _lc_step; END LOOP; END $lockcast$")
    assert not back_to_back(sql, 100) and abs(loop_pause_s(sql) - 0.1) < 1e-12
    fc = NS(index=1, line=1, sql=sql, locks=[], error=None, transactions=100, seconds=30.0, lo=15.0, hi=60.0,
            twin_seconds=1.0, lock_timeout="0", notes=[],
            tuples_prod={"public.t": {"read": 1e6, "written": 1e6, "locked_rows": 1e6, "fixed": False}})
    ep = next(e for e in build_episodes([fc], [[0]], {"public.t": 1e6}, {"public.t"}) if e.blocks == "row-write")
    assert abs(ep.seconds - 0.20) < 1e-9         # 30 s / 100 batches = 0.3 s, minus the 0.1 s pause (no probe sampling period)


def test_short_pause_stays_back_to_back():
    sql = "DO $$ BEGIN WHILE true LOOP UPDATE t SET a = 1; COMMIT; PERFORM pg_sleep(0.01); END LOOP; END $$"
    assert back_to_back(sql, 10)
    assert not back_to_back(sql.replace('0.01', '0.1'), 10)


def test_short_sql_does_not_hide_pause_or_loop():
    from lockcast.sqlsplit import Statement
    from lockcast.rewrite import sql_for_twin, BATCH_PAUSE_S
    sql = ("DO $lockcast$ DECLARE _lc_lo bigint; _lc_hi bigint; _lc_step bigint := 10000; BEGIN "
           "SELECT min(id), max(id) INTO _lc_lo, _lc_hi FROM public.users; "
           "WHILE _lc_lo <= _lc_hi LOOP UPDATE public.users SET plan_id = plan_id "
           "WHERE id >= _lc_lo AND id < _lc_lo + _lc_step; COMMIT; "
           f"PERFORM pg_sleep({BATCH_PAUSE_S}); _lc_lo := _lc_lo + _lc_step; END LOOP; END $lockcast$")
    short = Statement(index=1, line=1, sql=sql, kind="RawStmt").short
    assert "pg_sleep" not in short and "LOOP" not in short
    assert loop_pause_s(short) == 0 and back_to_back(short, 100) is False
    assert abs(loop_pause_s(sql) - 0.1) < 1e-12 and not back_to_back(sql, 100)
    twin = sql_for_twin(sql)
    assert "pg_sleep" not in twin and "_lc_step" in twin
    assert sql_for_twin("SELECT pg_sleep(0.1)") == "SELECT pg_sleep(0.1)"  # user sleep left alone
