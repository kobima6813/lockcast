"""Unit tests for v3 policy, extractors, enum undo, ranges, lag, queue interval, no-twin."""
from __future__ import annotations

import math

from lockcast.enumundo import undo_add_value_sql
from lockcast.extract import extract_sql, from_alembic, from_rails
from lockcast.lag import lag_seconds
from lockcast.model import SIGMA_FLOOR, Z90
from lockcast.policy import (DEFAULT_CONFLICTING_QPS, DANGER_BLOCKED_QUERIES, budget_seconds,
                             conflicting_qps, is_dangerous, speed_factor)
from lockcast.queueint import bootstrap_quantile_interval
from lockcast.rewrite import propose, retry_wrap
from lockcast.sqlsplit import split_statements


def test_default_budget_is_one_production_second_without_workload():
    assert DEFAULT_CONFLICTING_QPS == 100
    assert DANGER_BLOCKED_QUERIES == 100
    assert budget_seconds(None, "public.orders") == 1.0
    assert is_dangerous(1.0, None, "public.orders")
    assert not is_dangerous(0.99, None, "public.orders")
    assert not is_dangerous(0.04, None, "public.orders")  # floor


def test_busy_table_tightens_budget():
    prof = {"workload": {"tables": {"public.orders": {"scans_per_s": 400, "rows_written_per_s": 100}}}}
    assert conflicting_qps(prof, "public.orders") == 500
    assert abs(budget_seconds(prof, "public.orders") - 0.2) < 1e-9
    assert is_dangerous(0.25, prof, "public.orders")
    assert not is_dangerous(0.1, prof, "public.orders")


def test_speed_factor_median():
    prod = {"cpu": {"seconds": 2.0}, "seq": {"seconds": 4.0}, "upd": {"seconds": 2.0}}
    this = {"cpu": {"seconds": 1.0}, "seq": {"seconds": 2.0}, "upd": {"seconds": 1.0}}
    assert abs(speed_factor(prod, this) - 2.0) < 1e-9
    assert speed_factor(None, this) == 1.0
    # v0.11.5: default profile stores CPU only; twin still has seq/upd. Overlap is the CPU ratio.
    prod_cpu = {"cpu": {"seconds": 2.0}}
    assert abs(speed_factor(prod_cpu, this) - 2.0) < 1e-9


def test_range_constants_calibrated_for_90pct():
    assert abs(Z90 - 1.64485) < 1e-6
    assert SIGMA_FLOOR >= 0.30
    # a unit-ratio interval at the floor is at least 0.59x-1.69x
    lo = math.exp(-Z90 * SIGMA_FLOOR)
    hi = math.exp(Z90 * SIGMA_FLOOR)
    assert lo <= 0.65 and hi >= 1.5


def test_enum_undo_rebuilds_type():
    sql = undo_add_value_sql("public.order_status", "returned",
                             ["pending", "paid", "shipped", "delivered", "cancelled", "refunded"])
    assert "RENAME TO order_status_old_lockcast" in sql
    assert "CREATE TYPE public.order_status AS ENUM" in sql
    assert "returned" not in sql.split("ENUM", 1)[1].split(";", 1)[0]
    assert "DROP TYPE public.order_status_old_lockcast" in sql


def test_extract_django_sqlmigrate():
    sql, runner = extract_sql("0001.py", """-- runner: django
BEGIN;
CREATE INDEX "users_last_login_idx" ON "users" ("last_login");
COMMIT;
""")
    assert runner == "django"
    assert "CREATE INDEX" in sql


def test_extract_rails_add_index():
    text = """
class AddIdx < ActiveRecord::Migration[7.1]
  def change
    add_index :orders, :created_at, algorithm: :concurrently
  end
end
"""
    sql = from_rails(text)
    assert "CREATE INDEX CONCURRENTLY" in sql
    assert "orders" in sql


def test_extract_alembic_check():
    text = "op.create_check_constraint('ck_stock', 'products', 'stock >= 0')"
    sql = from_alembic(text)
    assert "ADD CONSTRAINT ck_stock CHECK (stock >= 0)" in sql


def test_extract_flyway():
    sql, runner = extract_sql("V12__backfill.sql", "-- runner: flyway\nALTER TABLE products ADD COLUMN clearance boolean;\n")
    assert runner == "flyway"
    assert "clearance" in sql


def test_retry_wrap_on_alter_not_on_concurrently():
    wrapped = retry_wrap("ALTER TABLE users ALTER COLUMN note SET NOT NULL", "500ms")
    assert "lockcast_retry" in wrapped
    assert "lock_not_available" in wrapped
    plain = retry_wrap("CREATE INDEX CONCURRENTLY foo ON users (id)", "500ms")
    assert "lockcast_retry" not in plain


def test_type_swap_is_proposed_for_unconstrained_column():
    sql = "ALTER TABLE users ALTER COLUMN legacy_score TYPE varchar(64);"
    sts = split_statements(sql)
    # minimal profile table with int pk and unconstrained text column
    tables = {"public.users": {
        "schema": "public", "name": "users",
        "columns": [
            {"name": "id", "notnull": True, "identity": "d", "typname": "int8", "base": "int8"},
            {"name": "legacy_score", "notnull": False, "type": "text", "typname": "text", "base": "text"},
        ],
        "indexes": [{"name": "users_pkey", "primary": True, "unique": True, "cols": ["id"]}],
        "constraints": [{"name": "users_pkey", "type": "p", "cols": ["id"]}],
    }}
    # pretend the twin rewrote
    from types import SimpleNamespace
    fc = SimpleNamespace(index=1, rewrote=["public.users"], seconds=5.0)
    rw = propose(sts, [fc], {"tables": tables, "server_version_num": 170000})
    text = rw.sql()
    assert rw.changed
    assert "ADD COLUMN" in text and "_lcnew" in text
    assert "RENAME COLUMN" in text


def test_lag_forecast_has_a_range():
    lag = lag_seconds(100 * 1024 * 1024, None)
    assert lag["lo"] < lag["seconds"] < lag["hi"]
    assert lag["source"] == "default_50MiB_s"


def test_queue_interval_covers_point():
    xs = [0.1, 0.2, 0.5, 0.8, 2.0, 2.2, 2.4, 2.4, 2.5, 2.8] * 5
    iv = bootstrap_quantile_interval(xs, p=0.9, level=0.9, n_boot=500, seed=1)
    assert iv["lo"] <= iv["point"] <= iv["hi"]
    assert iv["n"] == 50


def test_no_twin_skips_index_on_new_table():
    from lockcast.notwin import check
    prof = {"tables": {"public.users": {"heap_bytes": 300_000_000, "toast_bytes": 0, "rows": 2_000_000}},
            "database_bytes": 9_000_000_000}
    sql = "CREATE TABLE webhook_endpoints (id bigserial PRIMARY KEY, url text);\nCREATE INDEX webhook_endpoints_url_idx ON webhook_endpoints (url);"
    rep = check(prof, [("new.sql", sql)])
    assert rep.files[0].verdict == "safe"


def test_no_twin_flags_blocking_index_on_large_table():
    from lockcast.notwin import check
    prof = {"tables": {"public.orders": {"heap_bytes": 3_000_000_000, "toast_bytes": 0, "rows": 20_000_000}},
            "database_bytes": 9_000_000_000}
    sql = "CREATE INDEX orders_ref_idx ON orders (external_ref);"
    rep = check(prof, [("idx.sql", sql)])
    assert rep.files[0].verdict == "dangerous"
    assert rep.files[0].worst_seconds > 1.0


def test_lock_timeout_for_accepts_none_budget():
    from lockcast.rewrite import lock_timeout_for
    assert lock_timeout_for(None) == lock_timeout_for(1.0)
    assert lock_timeout_for(0) == lock_timeout_for(1.0)


def test_no_twin_does_not_trust_a_cached_scan_benchmark():
    """A cached count(*) runs at ~1M pages/s; an index build does not. 28k pages must not be estimated at 20 ms."""
    from lockcast.notwin import check
    prof = {"tables": {"public.orders": {"heap_bytes": 234_061_824, "toast_bytes": 8192, "rows": 4_000_000}},
            "host_benchmark": {"ok": True, "seq": {"seconds": 0.006}}, "database_bytes": 1_000_000_000}
    rep = check(prof, [("idx.sql", "CREATE INDEX orders_created ON orders (created_at);")])
    assert rep.files[0].worst_seconds > 1.0
    assert rep.files[0].verdict == "dangerous"
