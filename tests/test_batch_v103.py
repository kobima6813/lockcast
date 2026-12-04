"""v10.3: back-to-back batched loop = one continuous row-lock stall ."""
from types import SimpleNamespace as NS

from lockcast.model import back_to_back, build_episodes, hot_run_batches

LOOP = """DO $$
DECLARE lo bigint := 1; hi bigint; step bigint := 20000;
BEGIN
  SELECT max(id) INTO hi FROM users;
  WHILE lo <= hi LOOP
    UPDATE users SET is_active = true WHERE id >= lo AND id < lo + step;
    COMMIT;
    lo := lo + step;
  END LOOP;
END $$;"""
PAUSED = LOOP.replace("COMMIT;", "COMMIT;\n    PERFORM pg_sleep(0.25);")


def _fc(sql, k, seconds=14.3):
    return NS(index=1, line=1, sql=sql, locks=[], error=None, transactions=k, seconds=seconds, lo=seconds * 0.5,
              hi=seconds * 2, twin_seconds=0.34, lock_timeout="0", notes=[],
              tuples_prod={"public.users": {"read": 2e6, "written": 2e6, "locked_rows": 2e6, "fixed": False}})


def _row_ep(eps):
    return next(e for e in eps if e.blocks == "row-write")


def test_detection():
    assert back_to_back(LOOP, 98)
    assert not back_to_back(PAUSED, 98)                       # a pause splits it into per-batch stalls
    assert not back_to_back(LOOP, 1)                          # one commit = not a batched loop
    assert not back_to_back("UPDATE users SET a = 1", 1)
    assert not back_to_back("DO $$ BEGIN FOR i IN 1..3 LOOP PERFORM 1; END LOOP; END $$", 3)   # no commit in it


def test_back_to_back_loop_is_one_stall_over_the_whole_loop():
    fc = _fc(LOOP, 98)
    ep = _row_ep(build_episodes([fc], [[0]], {"public.users": 2e6}, {"public.users"}))
    assert abs(ep.seconds - 14.3) < 1e-9                      # no measured hot rows: total loop time
    assert any("back-to-back" in n for n in fc.notes)


def test_paused_loop_keeps_per_batch_stall():
    fc = _fc(PAUSED, 98)
    ep = _row_ep(build_episodes([fc], [[0]], {"public.users": 2e6}, {"public.users"}))
    per = 14.3 / 98                                          # v10.3+pause: the 0.25 s pauses hold no row lock
    assert abs(ep.seconds - max(per - 0.25, 0.1 * per)) < 1e-9


def test_measured_hot_rows_bound_the_stall():
    wl = {"tables": {"public.users": {"hot_rows": 5}}}
    fc = _fc(LOOP, 100, seconds=10.0)
    ep = _row_ep(build_episodes([fc], [[0]], {"public.users": 2e6}, {"public.users"}, workload=wl))
    assert 0.1 <= ep.seconds < 1.0                            # a few hot rows: a short run of hot batches
    wl["tables"]["public.users"]["hot_rows"] = 1e6            # every batch holds hot rows: the whole loop
    fc = _fc(LOOP, 100, seconds=10.0)
    ep = _row_ep(build_episodes([fc], [[0]], {"public.users": 2e6}, {"public.users"}, workload=wl))
    assert abs(ep.seconds - 10.0) < 1e-9


def test_hot_run_batches_shape():
    assert hot_run_batches(100, None) == 100.0
    assert hot_run_batches(100, 0) == 1.0
    assert hot_run_batches(1, 50) == 1.0
    a, b, c = hot_run_batches(100, 10), hot_run_batches(100, 100), hot_run_batches(100, 400)
    assert 1.0 <= a < b < c <= 100.0
