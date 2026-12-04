"""C1/C3 miss: fc.sql is Statement.short (110 chars) and loses LOOP/COMMIT, so back_to_back never fired."""
from types import SimpleNamespace as NS

from lockcast.model import back_to_back, build_episodes, stmt_sql
from lockcast.sqlsplit import Statement

FULL = ("DO $$ DECLARE lo bigint := 1; hi bigint; step bigint := 20000; BEGIN "
        "SELECT max(id) INTO hi FROM users; WHILE lo <= hi LOOP "
        "UPDATE users SET is_active = true WHERE id >= lo AND id < lo + step; "
        "COMMIT; lo := lo + step; END LOOP; END $$;")

def test_short_display_text_drops_loop_but_full_sql_is_back_to_back():
    st = Statement(index=1, line=1, sql=FULL, kind="RawStmt")
    assert "LOOP" not in st.short and "COMMIT" not in st.short
    assert not back_to_back(st.short, 100)
    assert back_to_back(FULL, 100)

def test_build_episodes_uses_full_sql_so_stall_is_the_whole_loop():
    fc = NS(index=1, line=1, sql=Statement(index=1, line=1, sql=FULL, kind="x").short,
            full_sql=FULL, locks=[], error=None, transactions=100, seconds=15.0, lo=10.0, hi=20.0,
            twin_seconds=0.4, lock_timeout="0", notes=[],
            tuples_prod={"public.users": {"read": 2e6, "written": 2e6, "locked_rows": 2e6, "fixed": False}})
    ep = next(e for e in build_episodes([fc], [[0]], {"public.users": 2e6}, {"public.users"}) if e.blocks == "row-write")
    assert abs(ep.seconds - 15.0) < 1e-9          # whole loop, not 15/100
    assert any("back-to-back" in n for n in fc.notes)
    assert "LOOP" in stmt_sql(fc)
