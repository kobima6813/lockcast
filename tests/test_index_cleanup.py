"""Build SQL never drops an index by name; failure cleanup is a separate, guarded, commented-out step.

Text-level checks. The same behaviour is run on a real Postgres in test_index_rerun_pg.py.
"""
import re

from lockcast import cleanup
from test_rewrite import rewrite, texts


def executable(sql: str) -> str:
    """The file with its comments removed: what actually runs."""
    return "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--"))


def test_build_sql_has_no_drop_index(toy_profile):
    for sql in ("CREATE INDEX invoices_ref_idx ON invoices (ref);",
                "ALTER TABLE invoices ADD CONSTRAINT invoices_ref_key UNIQUE (ref);",
                "REINDEX INDEX invoices_pkey;"):
        out = rewrite(sql, toy_profile).sql()
        assert not re.search(r"(?i)\bDROP\s+INDEX", executable(out)), out


def test_build_is_idempotent_create_if_not_exists(toy_profile):
    t = texts(rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", toy_profile))
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS invoices_ref_idx ON invoices (ref)" in t
    assert not any(s.upper().startswith("DROP INDEX") for s in t)


def test_guard_stops_the_script_on_an_invalid_leftover(toy_profile):
    t = texts(rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", toy_profile))
    guard = next(s for s in t if s.startswith("DO $lockcast_guard$"))
    assert "NOT i.indisvalid" in guard and "RAISE EXCEPTION" in guard and "DROP" not in guard
    assert t.index(guard) == t.index("CREATE INDEX CONCURRENTLY IF NOT EXISTS invoices_ref_idx ON invoices (ref)") + 1


def test_cleanup_is_separate_and_fully_commented_out(toy_profile):
    out = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", toy_profile).sql()
    head, _, tail = out.partition("FAILURE CLEANUP")
    assert tail, out
    assert "DROP INDEX" not in executable(out)
    assert "only after a CONCURRENTLY build above failed" in tail or "Use it only after" in tail
    # every line of the section is a comment
    section = out[out.index("-- ---"):] if "-- ---" in out else out
    assert all(l.startswith("--") for l in section.splitlines() if l.strip())


def test_cleanup_targets_only_invalid_indexes_on_the_named_table(toy_profile):
    rw = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", toy_profile)
    q = rw.cleanup_sql()
    assert "NOT i.indisvalid" in q
    assert "i.indrelid = to_regclass('invoices')" in q
    assert "ic.relname = 'invoices_ref_idx'" in q
    assert "pg_stat_progress_create_index" in q          # not an index another session is still building
    assert "DROP INDEX CONCURRENTLY %I.%I" in q          # generated, never a fixed name


def test_reindex_cleanup_uses_the_suffix_only_together_with_invalidity(toy_profile):
    rw = rewrite("REINDEX INDEX invoices_pkey;", toy_profile)
    assert "REINDEX INDEX CONCURRENTLY invoices_pkey" in texts(rw)
    q = rw.cleanup_sql()
    assert "_ccnew" in q and "NOT i.indisvalid" in q
    assert "to_regclass('invoices_pkey')" in q


def test_quoted_and_schema_qualified_names():
    t = cleanup.build_target('CREATE INDEX CONCURRENTLY "My Idx" ON "S"."T t" (a)')
    assert t == {"kind": "create", "index": "My Idx", "table": '"S"."T t"'}
    q = cleanup.cleanup_sql(t)
    assert "to_regclass('\"S\".\"T t\"')" in q and "ic.relname = 'My Idx'" in q
    assert cleanup.build_target("CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON ONLY t (a)")["table"] == "t"
    assert cleanup.build_target("SELECT 1") is None


def test_with_if_not_exists_is_idempotent_and_leaves_other_sql_alone():
    s = "CREATE UNIQUE INDEX CONCURRENTLY i ON t (a)"
    once = cleanup.with_if_not_exists(s)
    assert once == "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a)"
    assert cleanup.with_if_not_exists(once) == once
    assert cleanup.with_if_not_exists("DROP INDEX CONCURRENTLY i") == "DROP INDEX CONCURRENTLY i"


def test_tune_plan_candidate_ddl_gets_the_same_treatment():
    from lockcast.tune import Candidate
    c = Candidate(table="public.orders", keys=["created_at"], name="idx_orders_created")
    ddl = c.ddl(concurrently=True)
    t = cleanup.build_target(ddl)
    assert t and t["index"] == "idx_orders_created" and t["table"] == "public.orders"
    assert cleanup.with_if_not_exists(ddl).startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS ")
    assert "to_regclass('public.orders')" in cleanup.cleanup_sql(t)
