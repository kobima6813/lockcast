"""Loss review is independent of timing, table size and synthetic distributions."""
from dataclasses import asdict

import pytest
from pglast import parse_sql

from lockcast.safety import analyze
from lockcast.sqlsplit import split_statements


def risks(sql, profile=None):
    statements = split_statements(sql)
    assert statements and not any(st.parse_error for st in statements), statements
    return analyze(statements, profile or {})


@pytest.mark.parametrize("sql,code,candidate", [
    ("DROP TABLE IF EXISTS invoices", "drop-table", 'RENAME TO "invoices__retired"'),
    ("ALTER TABLE invoices DROP COLUMN IF EXISTS ref", "drop-column", 'RENAME COLUMN "ref" TO "ref__retired"'),
    ("TRUNCATE ONLY public.invoices RESTART IDENTITY", "truncate", 'ADD COLUMN "lockcast_retired_at"'),
    ("DELETE FROM invoices", "delete-all", 'ADD COLUMN "lockcast_retired_at"'),
    ("UPDATE invoices SET ref = NULL", "update-all", 'SELECT pg_catalog.count(*)'),
])
def test_loss_on_whole_target_and_different_first_step(toy_profile, sql, code, candidate):
    risk, = risks(sql, toy_profile)
    assert (risk.code, risk.category, risk.table) == (code, "data-loss", "public.invoices")
    assert risk.estimated_rows == 2_000_000 and "estimate" in risk.message
    assert candidate in risk.alternative_sql and risk.advice
    assert len(parse_sql(risk.alternative_sql)) == 1
    assert risks(risk.alternative_sql, toy_profile) == []
    assert "verified" not in str(asdict(risk))


@pytest.mark.parametrize("expr", ["TRUE", "1 = 1", "NOT false", "1 <> 2", "1 < 2 AND true", "id < 7 OR (4 >= 3)", "'x' = 'x'"])
def test_constant_true_predicate(toy_profile, expr):
    risk, = risks(f"DELETE FROM invoices WHERE {expr}", toy_profile)
    assert risk.code == "delete-all" and "always-true" in risk.message
    assert risk.estimated_rows == 2_000_000


@pytest.mark.parametrize("sql,code", [
    ("UPDATE invoices SET ref='x' WHERE cents IS NOT NULL", "scoped-update"),
    ("DELETE FROM invoices WHERE id = 34", "scoped-delete"),
    ("DELETE FROM invoices WHERE (id IS NULL OR id IS NOT NULL)", "scoped-delete"),
    ("DELETE FROM invoices WHERE false", "scoped-delete"),
    ("DELETE FROM invoices USING accounts WHERE true", "delete-all"),
    ("UPDATE invoices SET ref = 'ok' FROM accounts", "update-all"),
    ("MERGE INTO invoices USING accounts ON invoices.id = accounts.id WHEN MATCHED THEN DELETE", "merge-write"),
    ("INSERT INTO invoices(id) VALUES(1) ON CONFLICT (id) DO UPDATE SET ref='x'", "upsert"),
])
def test_never_estimate_arbitrary_filters_or_joins(toy_profile, sql, code):
    risk, = risks(sql, toy_profile)
    assert risk.code == code
    assert risk.estimated_rows is None
    assert risk.alternative_sql and "WHERE" not in risk.alternative_sql


@pytest.mark.parametrize("sql", [
    "CREATE INDEX CONCURRENTLY i ON invoices (ref)",
    "ALTER TABLE invoices ADD COLUMN deleted_at timestamptz",
    "/* DROP SCHEMA public CASCADE */ SELECT 'DROP TABLE invoices; DELETE FROM invoices;'",
    "SELECT $$DELETE FROM invoices;$$",
    'ALTER TABLE invoices ADD COLUMN "DROP COLUMN" text',
    "CREATE TABLE t (id serial, foo text DEFAULT 'TRUNCATE invoices')",
    "EXPLAIN DELETE FROM invoices",
    "EXPLAIN (ANALYZE FALSE) DELETE FROM invoices",
    "ALTER TABLE invoices ALTER COLUMN ref TYPE varchar(80)",
    "ALTER TABLE invoices ALTER COLUMN ref TYPE text",
    "ALTER TABLE invoices ALTER COLUMN cents TYPE bigint",
    "ALTER TABLE invoices ALTER COLUMN cents TYPE bigint USING cents::bigint",
])
def test_no_loss_finding_for_non_destructive_sql(sql, toy_profile):
    assert risks(sql, toy_profile) == []


def test_multiple_targets_and_lines(toy_profile):
    r = risks("""SELECT 1;
-- next
TRUNCATE accounts, invoices CASCADE;
ALTER TABLE invoices ADD COLUMN x text, DROP COLUMN ref, DROP COLUMN cents CASCADE;
DROP TABLE accounts, invoices;
""", toy_profile)
    assert [(i.code, i.statement, i.line) for i in r] == [
        ("truncate", 2, 3), ("truncate", 2, 3), ("cascade", 2, 3),
        ("drop-column", 3, 4), ("drop-column", 3, 4), ("cascade", 3, 4),
        ("drop-table", 4, 5), ("drop-table", 4, 5)]
    assert [i.estimated_rows for i in r[:2]] == [1_000, 2_000_000]
    assert [i.column for i in r if i.column] == ["ref", "cents"]


def test_missing_target_and_empty_stats_are_not_a_waiver():
    r, = risks("DROP TABLE invoices")
    assert r.estimated_rows is None
    r, = risks("DELETE FROM invoices", {"tables": {"public.invoices": {"rows": 0}}})
    assert r.code == "delete-all" and r.estimated_rows == 0


@pytest.mark.parametrize("sql", [
    'DROP TABLE "My Schema"."a""b; DROP TABLE x; --"',
    'ALTER TABLE "public"."Invoice" DROP COLUMN "memo""; DELETE FROM invoices; --"',
    'TRUNCATE "a.b"."x y"',
    'DELETE FROM "public"."--orders" WHERE some_func()',
    'DROP TABLE "' + "א" * 31 + '"',
])
def test_candidate_quotes_identifiers_and_ignores_user_expressions(sql):
    risk = risks(sql)[0]
    assert risk.alternative_sql and "some_func" not in risk.alternative_sql
    assert len(parse_sql(risk.alternative_sql)) == 1
    assert not risks(risk.alternative_sql)


@pytest.mark.parametrize("sql,code", [
    ("WITH gone AS (DELETE FROM invoices RETURNING *) SELECT * FROM gone", "delete-all"),
    ("WITH u AS (UPDATE invoices SET ref=NULL RETURNING *) INSERT INTO archive SELECT * FROM u", "update-all"),
    ("EXPLAIN (ANALYZE TRUE) DELETE FROM invoices", "delete-all"),
    ("DROP SCHEMA IF EXISTS s CASCADE", "drop-schema"),
    ("DROP OWNED BY me", "drop-objects"),
    ("DROP DATABASE demo", "drop-objects"),
    ("DROP TYPE foo CASCADE", "cascade"),
    ("ALTER TABLE invoices DROP CONSTRAINT x CASCADE", "cascade"),
    ("ALTER TABLE invoices ADD FOREIGN KEY (account_id) REFERENCES accounts ON DELETE CASCADE", "cascade-fk"),
    ("SELECT billing.purge_invoices()", "unknown-function"),
    ("EXECUTE some_query", "unsupported-sql"),
    ("COPY invoices FROM STDIN", "unsupported-sql"),
])
def test_additional_paths(sql, code):
    assert code in {r.code for r in risks(sql)}


def test_cascading_foreign_keys(toy_profile):
    toy_profile["tables"]["public.invoices"]["constraints"].append({
        "ref_table": "public.accounts", "type": "f",
        "def": "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE",
    })
    r, = risks("DELETE FROM accounts", toy_profile)
    assert "ON DELETE CASCADE" in r.message and "public.invoices" in r.message
    assert r.estimated_rows == 1_000  # parent only


@pytest.mark.parametrize("sql,inner", [
    ("DO $$ BEGIN DELETE FROM invoices; END $$", "delete-all"),
    ("DO $x$ BEGIN IF true THEN EXECUTE 'TRUNCATE invoices'; END IF; END $x$", "truncate"),
    ("CREATE OR REPLACE FUNCTION f() RETURNS void AS $$ BEGIN UPDATE invoices SET ref='x'; END; $$ LANGUAGE plpgsql", "update-all"),
    ("CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ DELETE FROM invoices; $$", "delete-all"),
    ("CREATE PROCEDURE p() LANGUAGE sql AS $$ DROP TABLE invoices; $$", "drop-table"),
    ("CREATE FUNCTION f() RETURNS void LANGUAGE sql BEGIN ATOMIC DELETE FROM invoices; END", "delete-all"),
    ("DO $$ BEGIN EXECUTE format('DROP TABLE %I', tablename); END $$", None),
    ("DO $$ BEGIN RAISE NOTICE 'DROP TABLE invoices'; END $$", None),
    ("CALL truncate_all()", None),
])
def test_opaque_programs_and_conditional_findings(sql, inner, toy_profile):
    r = risks(sql, toy_profile)
    assert r[0].code == "opaque-program" and r[0].category == "unverified"
    assert all(i.estimated_rows is None for i in r)
    loss = [i for i in r if i.category == "data-loss"]
    if inner:
        assert [i.code for i in loss] == [inner]
        assert "if the body runs" in loss[0].message
    else:
        assert not loss


@pytest.mark.parametrize("old,target,narrow", [
    ("text", "varchar(255)", True),
    ("character varying(80)", "varchar(20)", True),
    ("integer", "smallint", True),
    ("bigint", "integer", True),
    ("numeric", "decimal(9,2)", True),
    ("numeric(10,2)", "numeric(12,1)", True),
    ("numeric(10,2)", "numeric(11,4)", True),
    ("numeric(10,2)", "numeric(11,3)", False),
    ("numeric(10,2)", "numeric", False),
    ("bigint", "numeric(19)", False),
    ("timestamp without time zone", "timestamp(2)", True),
    ("timestamp(2) with time zone", "timestamptz(4)", False),
    ("timestamp with time zone", "date", True),
    ("double precision", "real", True),
])
def test_type_ranges_without_reading_column_values(old, target, narrow):
    profile = {"tables": {"public.t": {"columns": [{"name": "x", "type": old}], "rows": 99}}}
    result = risks(f"ALTER TABLE t ALTER x TYPE {target}", profile)
    if narrow:
        risk, = result
        assert risk.code == "type-narrowing" and risk.column == "x"
        assert "ADD COLUMN" in risk.alternative_sql and not risks(risk.alternative_sql)
        assert risk.estimated_rows is None
    else:
        assert not result


def test_unknown_type_and_destructive_using(toy_profile):
    risk, = risks("ALTER TABLE invoices ALTER COLUMN cents TYPE custom.money", toy_profile)
    assert risk.code == "unknown-conversion" and risk.alternative_sql is None
    risk, = risks("ALTER TABLE invoices ALTER COLUMN cents TYPE bigint USING 0", toy_profile)
    assert risk.code == "using-expression"
    assert "USING" not in risk.alternative_sql
