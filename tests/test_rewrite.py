"""The safe-rewrite generator (text level; proving the rewrites needs a database, see test_integration)."""
from lockcast.intent import apply as apply_intent
from lockcast.rewrite import propose
from lockcast.sqlsplit import split_statements
from lockcast.twin import closure_of, plan_twin


class FC:
    def __init__(self, index, rewrote=()):
        self.index, self.rewrote = index, list(rewrote)


def rewrite(sql, profile, rewrote=None, **kw):
    sts = split_statements(sql)
    fcs = [FC(s.index, (rewrote or {}).get(s.index, ())) for s in sts]
    rw = propose(sts, fcs, profile, **kw)
    for s in split_statements(rw.sql()):
        assert not s.parse_error, s.sql          # everything lockcast suggests must at least parse
    return rw


def texts(rw):
    return [s.sql for s in rw.steps]


def test_plain_index_becomes_concurrent(toy_profile):
    rw = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", toy_profile)
    assert rw.changed
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS invoices_ref_idx ON invoices (ref)" in texts(rw)
    assert rw.sql().startswith("-- lockcast: no-transaction")


def test_index_on_a_table_created_in_the_same_migration_is_left_alone(toy_profile):
    rw = rewrite("CREATE TABLE fresh (id int); CREATE INDEX fresh_idx ON fresh (id);", toy_profile)
    assert not rw.changed


def test_foreign_key_is_split_into_not_valid_and_validate(toy_profile):
    rw = rewrite("ALTER TABLE invoices ADD CONSTRAINT inv_acc_fk FOREIGN KEY (account_id) REFERENCES accounts (id);",
                 toy_profile)
    t = texts(rw)
    assert any("NOT VALID" in s and "inv_acc_fk" in s for s in t)
    assert "ALTER TABLE invoices VALIDATE CONSTRAINT inv_acc_fk" in t


def test_unnamed_constraint_uses_the_name_postgres_gave_it(toy_profile):
    sql = "ALTER TABLE invoices ADD FOREIGN KEY (account_id) REFERENCES accounts (id);"
    assert not rewrite(sql, toy_profile).changed                       # no name known: cannot VALIDATE it later
    learned = {("public.invoices", "f", ("account_id",)): "invoices_account_id_fkey"}
    rw = rewrite(sql, toy_profile, learned=learned)
    assert "ALTER TABLE invoices VALIDATE CONSTRAINT invoices_account_id_fkey" in texts(rw)


def test_set_not_null_uses_a_validated_check(toy_profile):
    rw = rewrite("ALTER TABLE invoices ALTER COLUMN cents SET NOT NULL;", toy_profile)
    t = texts(rw)
    assert t[0].endswith("CHECK (cents IS NOT NULL) NOT VALID")
    assert "VALIDATE CONSTRAINT lockcast_nn_cents" in t[1]
    assert t[2] == "ALTER TABLE invoices ALTER COLUMN cents SET NOT NULL"
    assert t[3] == "ALTER TABLE invoices DROP CONSTRAINT lockcast_nn_cents"


def test_set_not_null_on_a_column_that_already_is_stays(toy_profile):
    assert not rewrite("ALTER TABLE invoices ALTER COLUMN account_id SET NOT NULL;", toy_profile).changed


def test_unique_constraint_is_built_concurrently_then_attached(toy_profile):
    rw = rewrite("ALTER TABLE invoices ADD CONSTRAINT invoices_ref_key UNIQUE (ref);", toy_profile)
    t = texts(rw)
    assert "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS invoices_ref_key ON invoices (ref)" in t
    assert t[-1] == "ALTER TABLE invoices ADD CONSTRAINT invoices_ref_key UNIQUE USING INDEX invoices_ref_key"


def test_volatile_default_only_rewritten_when_the_twin_showed_a_table_rewrite(toy_profile):
    sql = "ALTER TABLE invoices ADD COLUMN token uuid NOT NULL DEFAULT gen_random_uuid();"
    assert not rewrite(sql, toy_profile).changed                       # nothing measured: leave it
    rw = rewrite(sql, toy_profile, rewrote={1: ["public.invoices"]})
    t = texts(rw)
    assert t[0] == "ALTER TABLE invoices ADD COLUMN token uuid"
    assert t[1] == "ALTER TABLE invoices ALTER COLUMN token SET DEFAULT gen_random_uuid()"
    assert "WHILE _lc_lo <= _lc_hi LOOP" in t[2] and "COMMIT;" in t[2]
    assert rw.volatile_columns == ["public.invoices.token"]
    assert t[-1] == "ALTER TABLE invoices DROP CONSTRAINT lockcast_nn_token"


def test_constant_default_is_never_touched(toy_profile):
    rw = rewrite("ALTER TABLE invoices ADD COLUMN flag int DEFAULT 0;", toy_profile, rewrote={1: ["public.invoices"]})
    assert not rw.changed


def test_backfill_is_batched_on_the_primary_key_and_keeps_its_predicate(toy_profile):
    rw = rewrite("UPDATE invoices i SET status = 'void' WHERE i.cents IS NULL;", toy_profile)
    body = texts(rw)[0]
    assert "i.cents IS NULL AND (i.id >= _lc_lo AND i.id < _lc_lo + _lc_step)" in body
    assert "SELECT min(id), max(id) INTO _lc_lo, _lc_hi FROM invoices" in body


def test_backfill_without_integer_key_or_changing_the_key_is_not_automated(toy_profile):
    rw = rewrite("UPDATE events_nopk SET kind = 'x';", toy_profile)
    assert not rw.changed and rw.manual
    rw = rewrite("UPDATE invoices SET id = id + 1;", toy_profile)
    assert not rw.changed and rw.manual


def test_only_tables_over_budget_get_their_backfill_batched(toy_profile):
    rw = rewrite("UPDATE invoices SET status = 'x';", toy_profile, dml_tables=set())
    assert not rw.changed


def test_multi_command_alter_table_keeps_the_harmless_commands_together(toy_profile):
    rw = rewrite("ALTER TABLE invoices ADD COLUMN a int, ALTER COLUMN cents SET NOT NULL, ADD COLUMN b text;", toy_profile)
    t = texts(rw)
    assert t[0] == "ALTER TABLE invoices ADD COLUMN a integer"
    assert t[-1] == "ALTER TABLE invoices ADD COLUMN b text"


def test_maintenance_commands(toy_profile):
    rw = rewrite("REINDEX INDEX invoices_pkey; DROP INDEX invoices_pkey; REFRESH MATERIALIZED VIEW mv_totals;", toy_profile)
    assert texts(rw) == ["REINDEX INDEX CONCURRENTLY invoices_pkey", "DROP INDEX CONCURRENTLY invoices_pkey",
                         "REFRESH MATERIALIZED VIEW CONCURRENTLY mv_totals"]


def test_rewrites_with_no_online_form_are_explained_not_invented(toy_profile):
    rw = rewrite("ALTER TABLE invoices ALTER COLUMN cents TYPE bigint; VACUUM FULL invoices;", toy_profile,
                 rewrote={1: ["public.invoices"]})
    # type change now has an expand/contract rewrite when the column is unconstrained
    assert rw.changed
    joined = " ".join(texts(rw))
    assert "ADD COLUMN" in joined and "cents_lcnew" in joined
    assert any("VACUUM FULL" in s or "pg_repack" in m for s in texts(rw) for m in rw.manual) or rw.manual
    assert any("VACUUM FULL" in m or "pg_repack" in m or "pg_squeeze" in m for m in rw.manual)


def test_explicit_transaction_wrapper_is_dropped(toy_profile):
    rw = rewrite("BEGIN; CREATE INDEX i ON invoices (ref); COMMIT;", toy_profile)
    assert all(s.upper() not in ("BEGIN", "COMMIT") for s in texts(rw))


# ---- what the migration asserts about existing rows ------------------------------------------

def test_new_foreign_key_makes_the_twin_referentially_valid(toy_profile):
    sts = split_statements("ALTER TABLE invoices ADD CONSTRAINT fk FOREIGN KEY (account_id) REFERENCES accounts (id);")
    prof, notes = apply_intent(toy_profile, [sts])
    fks = [k for k in prof["tables"]["public.invoices"]["constraints"] if k["type"] == "f"]
    assert fks and fks[0]["ref_table"] == "public.accounts" and fks[0]["virtual"]
    assert [n["code"] for n in notes] == ["assumed-referential"]
    assert not [k for k in toy_profile["tables"]["public.invoices"]["constraints"] if k["type"] == "f"]   # original untouched
    assert "public.accounts" in closure_of(prof, {"public.invoices"})


def test_statistics_that_contradict_the_migration_are_reported(toy_profile):
    sts = split_statements("ALTER TABLE invoices ADD CONSTRAINT u UNIQUE (status);")
    prof, notes = apply_intent(toy_profile, [sts])
    assert [n["code"] for n in notes] == ["duplicates-in-statistics"]
    assert not any(ix.get("virtual") for ix in prof["tables"]["public.invoices"]["indexes"])
    toy_profile["tables"]["public.accounts"]["columns"][0]["stats"]["hist"] = ["1", "50", "100"]
    sts = split_statements("ALTER TABLE invoices ADD FOREIGN KEY (account_id) REFERENCES accounts;")
    _, notes = apply_intent(toy_profile, [sts])
    assert "orphans-in-statistics" in [n["code"] for n in notes]


def test_new_unique_key_on_several_columns_is_assumed(toy_profile):
    sts = split_statements("CREATE UNIQUE INDEX u ON invoices (account_id, ref);")
    prof, notes = apply_intent(toy_profile, [sts])
    assert [n["code"] for n in notes] == ["assumed-unique"]
    assert any(ix.get("virtual") and ix["cols"] == ["account_id", "ref"] for ix in prof["tables"]["public.invoices"]["indexes"])


# ---- sizing the twin -------------------------------------------------------------------------

def test_twin_stays_inside_the_budget_and_scales_only_touched_tables(toy_profile):
    plan = plan_twin(toy_profile, {"public.invoices"}, budget_fraction=0.05)
    top = plan.steps[0]
    assert plan.est_bytes <= plan.budget_bytes
    assert top["public.invoices"] <= 0.05 * 2_000_000 + 1
    assert "public.events_nopk" not in top                     # untouched tables get no rows
    assert [s["public.invoices"] for s in plan.steps] == sorted((s["public.invoices"] for s in plan.steps), reverse=True)
    assert len(plan.steps) == 3


def test_small_tables_are_kept_whole(toy_profile):
    plan = plan_twin(toy_profile, {"public.accounts"})
    assert plan.steps[0]["public.accounts"] == 1000


def test_backfill_from_now_is_flagged_as_differing_between_batches(toy_profile):
    rw = rewrite("UPDATE invoices SET status = 'x', ref = now()::text;", toy_profile)
    assert rw.changed and rw.volatile_columns == ["public.invoices.ref"] and rw.notes


def test_lock_timeout_is_restored_after_a_concurrent_build_not_reset(toy_profile):
    # RESET would hand the ACCESS EXCLUSIVE step that follows the server default (no timeout)
    rw = rewrite("ALTER TABLE invoices ADD CONSTRAINT invoices_ref_key UNIQUE (ref);", toy_profile)
    out = rw.sql(lock_timeout="3s")
    assert "RESET lock_timeout" not in out
    lines = [l for l in out.splitlines() if l and not l.startswith("--")]
    attach = next(i for i, l in enumerate(lines) if "USING INDEX" in l)
    timeouts = [l for l in lines[:attach] if l.startswith("SET lock_timeout")]
    assert timeouts[-1] == "SET lock_timeout = '3s';"


def test_rewrite_lock_timeout_leaves_half_the_budget_for_the_hold():
    from lockcast.rewrite import lock_timeout_for
    assert lock_timeout_for(1.0) == "500ms"
    assert lock_timeout_for(10.0) == "2s"
    assert lock_timeout_for(0.05) == "100ms"


def test_identity_column_is_added_then_filled_then_attached(toy_profile):
    rw = rewrite("ALTER TABLE invoices ADD COLUMN seq bigint GENERATED ALWAYS AS IDENTITY;", toy_profile)
    assert rw.changed
    joined = "\n".join(texts(rw))
    assert "ADD COLUMN seq bigint" in joined or "ADD COLUMN seq int8" in joined.lower() or "seq" in joined
    assert "CREATE SEQUENCE invoices_seq_seq" in joined
    assert "ADD GENERATED ALWAYS AS IDENTITY" in joined
    assert "SEQUENCE NAME invoices_seq_seq" in joined
    assert "nextval" in joined


def test_dynamic_create_index_in_a_do_block_becomes_concurrent(toy_profile):
    sql = """DO $$
BEGIN
  EXECUTE format('CREATE INDEX %I ON invoices (ref)', 'invoices_ref_idx');
END $$;"""
    rw = rewrite(sql, toy_profile)
    assert rw.changed
    assert any("CREATE INDEX CONCURRENTLY" in s and "invoices_ref_idx" in s for s in texts(rw))
