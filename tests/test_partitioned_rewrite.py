"""Partitioned parents: Postgres (13-17) has no CONCURRENTLY index build or drop and no NOT VALID foreign
key on them, so the safe rewrite must not emit those (it did, and the rewrite failed with
"cannot create index on partitioned table ... concurrently")."""
from conftest import _col, _table
from test_rewrite import rewrite, texts


def _with_parent(profile):
    profile["tables"]["public.events"] = _table(
        "events", 1_000_000,
        [_col("id", "bigint", "int8", notnull=True), _col("account_id", "bigint", "int8", notnull=True),
         _col("at", "timestamp with time zone", "timestamptz", cat="D")],
        indexes=[{"name": "events_at_idx", "bytes": 1, "unique": False, "primary": False, "valid": True, "def": "",
                  "method": "btree", "cols": ["at"], "partial": False, "has_expr": False}],
        kind="p")
    return profile


def test_index_on_a_partitioned_parent_is_not_made_concurrent(toy_profile):
    rw = rewrite("CREATE INDEX events_account_idx ON events (account_id);", _with_parent(toy_profile))
    assert not any("CONCURRENTLY" in s for s in texts(rw))
    assert any("partitioned" in m and "ATTACH PARTITION" in m for m in rw.manual)


def test_drop_of_a_partitioned_index_is_not_made_concurrent(toy_profile):
    rw = rewrite("DROP INDEX events_at_idx;", _with_parent(toy_profile))
    assert not any("CONCURRENTLY" in s for s in texts(rw))
    assert any("partitioned" in m for m in rw.manual)


def test_unique_key_on_a_partitioned_parent_is_left_as_is(toy_profile):
    rw = rewrite("ALTER TABLE events ADD CONSTRAINT events_id_key UNIQUE (id, at);", _with_parent(toy_profile))
    assert not any("CONCURRENTLY" in s or "USING INDEX" in s for s in texts(rw))
    assert any("partitioned" in m for m in rw.manual)


def test_foreign_key_on_a_partitioned_parent_is_not_split_not_valid(toy_profile):
    rw = rewrite("ALTER TABLE events ADD CONSTRAINT events_acc_fk FOREIGN KEY (account_id) REFERENCES accounts (id);",
                 _with_parent(toy_profile))
    assert not any("NOT VALID" in s for s in texts(rw))
    assert any("NOT VALID foreign key" in m for m in rw.manual)


def test_dynamic_index_on_a_partitioned_parent_is_not_made_concurrent(toy_profile):
    sql = "DO $$\nBEGIN\n  EXECUTE 'CREATE INDEX events_account_idx ON events (account_id)';\nEND $$;"
    rw = rewrite(sql, _with_parent(toy_profile))
    assert not any("CONCURRENTLY" in s for s in texts(rw))


def test_plain_tables_still_get_the_concurrent_rewrite(toy_profile):
    rw = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", _with_parent(toy_profile))
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS invoices_ref_idx ON invoices (ref)" in texts(rw)
