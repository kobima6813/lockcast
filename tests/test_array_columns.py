"""Only the type declaration of a new column may use builtin array syntax."""
import os

import pytest

from lockcast.agent_sql import unsupported_statement
from lockcast.gate import Gate
from lockcast.pgconn import connect, scalar
from lockcast.safety import analyze
from lockcast.sqlsplit import split_statements


@pytest.mark.parametrize("sql", [
    "ALTER TABLE accounts ADD COLUMN tags text[]",
    "ALTER TABLE public.accounts ADD labels pg_catalog.text[]",
    "ALTER TABLE accounts ADD COLUMN ids uuid ARRAY",
    "ALTER TABLE accounts ADD digits integer[5][2], ADD flags boolean[]",
    "ALTER TABLE accounts ADD labels varchar(50)[] DEFAULT '{}'",
    'CREATE TABLE a ("Tags" text[], values_seen numeric(12,3)[])',
    "CREATE TABLE a (tags text[]); SELECT a.tags FROM a",
])
def test_simple_array_declaration_is_eligible(toy_profile, sql):
    statements = split_statements(sql, raw=True)
    assert statements and all(not s.parse_error for s in statements)
    assert unsupported_statement(statements, toy_profile["tables"]) is None
    assert not analyze(statements, toy_profile)


@pytest.mark.parametrize("sql", [
    "ALTER TABLE accounts ADD tags other.text[]",
    "ALTER TABLE accounts ADD tags custom[]",
    "ALTER TABLE accounts ADD tags text[] DEFAULT unsafe()",
    "ALTER TABLE accounts ADD tags text[] DEFAULT '{}'::text[]",
    "ALTER TABLE accounts ADD tags text[], ALTER COLUMN email TYPE text[]",
    "ALTER TABLE accounts ADD tags text[], ALTER COLUMN email SET DEFAULT '{}'::text[]",
    "ALTER TABLE accounts ALTER COLUMN region TYPE text[] USING ARRAY[region]",
    "CREATE TABLE t (ids serial[])",
    "SELECT '{}'::text[]",
    "INSERT INTO accounts(region) VALUES ('{}'::text[])",
    "SELECT email FROM accounts WHERE region = ANY ('{}'::text[])",
    "UPDATE accounts SET email='{}'::text[]",
    "ANALYZE accounts",
    "CREATE VIEW v AS SELECT id FROM accounts",
])
def test_new_column_exception_does_not_admit_other_forms(toy_profile, sql):
    statements = split_statements(sql, raw=True)
    assert statements and all(not s.parse_error for s in statements)
    assert unsupported_statement(statements, toy_profile["tables"]) is statements[0]


@pytest.mark.parametrize("sql", [
    "ALTER TABLE accounts ADD tags text[], DROP COLUMN email",
    "ALTER TABLE accounts ADD tags text[]; DELETE FROM accounts",
    "ALTER TABLE accounts ADD tags text[]; UPDATE accounts SET email='lost'",
])
def test_companion_danger_still_visible(toy_profile, sql):
    statements = split_statements(sql, raw=True)
    assert unsupported_statement(statements, toy_profile["tables"]) is None
    assert any(r.category == "data-loss" for r in analyze(statements, toy_profile))


@pytest.mark.skipif(not os.getenv("LOCKCAST_TEST_DSN"), reason="requires a disposable LOCKCAST_TEST_DSN")
def test_array_add_requires_successful_rehearsal(toy_profile):
    dsn = os.environ["LOCKCAST_TEST_DSN"]
    with connect(dsn) as admin:
        toy_profile["server_version_num"] = int(scalar(admin, "SHOW server_version_num"))
    toy_profile["tables"] = {"public.accounts": toy_profile["tables"]["public.accounts"]}
    toy_profile["schema"] = {
        "pre_data": "CREATE TABLE accounts(id bigint PRIMARY KEY, email text NOT NULL, region text);",
        "post_data": "",
    }
    gate = Gate(toy_profile, dsn, budget=10)
    result = gate("ALTER TABLE accounts ADD COLUMN tags text[]")
    assert result["decision"] == "allow" and result["rehearsal"] == "measured", result
    assert not result["risks"] and not result["twin_warnings"]
    bad = gate("ALTER TABLE accounts ADD COLUMN tags text[], DROP COLUMN email")
    assert bad["decision"] == "block" and bad["verdict"] == "dangerous", bad
    assert any(r["code"] == "drop-column" for r in bad["risks"])
