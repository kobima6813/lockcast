"""Preflight only. Allowed syntax still needs a measured, clean engine report."""
from copy import deepcopy

import pytest

from lockcast.agent_sql import unsupported_statement
from lockcast.sqlsplit import split_statements


@pytest.mark.parametrize("sql", [
    "CREATE TABLE new_table(id bigserial PRIMARY KEY, v text)",
    "CREATE TABLE log (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, at timestamptz DEFAULT NOW())",
    "CREATE TABLE sales.items (id uuid, price numeric(10,2) CHECK (price>=0), UNIQUE(id))",
    "CREATE TABLE notes (id serial, account_id bigint REFERENCES accounts(id), v varchar(32) NOT NULL)",
    "INSERT INTO accounts(id, email) VALUES (9, 'a@b')",
    "INSERT INTO public.accounts VALUES (1, 'a@b', NULL), (2, 'c@d'::text, DEFAULT)",
    "INSERT INTO accounts DEFAULT VALUES",
    "COMMENT ON TABLE accounts IS 'user accounts'",
    "COMMENT ON COLUMN public.accounts.email IS 'public contact address'",
    "COMMENT ON CONSTRAINT accounts_pkey ON accounts IS 'PK'",
    "ALTER TABLE accounts ALTER COLUMN region SET DEFAULT ''",
    "ALTER TABLE accounts ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    "ALTER TABLE accounts ALTER COLUMN region DROP DEFAULT",
    "ALTER TABLE accounts ADD CONSTRAINT email_key UNIQUE(email)",
    "ALTER TABLE invoices ADD UNIQUE(ref, account_id)",
    "ALTER TABLE invoices ADD CONSTRAINT money CHECK(cents >= 0) NOT VALID",
    "ALTER TABLE invoices VALIDATE CONSTRAINT money",
    "ALTER TABLE invoices ADD FOREIGN KEY(account_id) REFERENCES accounts(id) ON UPDATE RESTRICT",
    "SELECT id, email FROM accounts WHERE id = 1",
    "SELECT public.accounts.email AS addr FROM public.accounts ORDER BY addr",
    "SELECT region AS area FROM public.accounts WHERE id > 0",
    "SELECT a.id, a.email AS contact FROM public.accounts a WHERE a.id IN (2, 5) ORDER BY a.id LIMIT 3 OFFSET 1",
    "SELECT email FROM accounts WHERE id BETWEEN 1 AND 5 AND region ILIKE 'u%'",
    "SELECT count(*) FROM public.accounts WHERE region IS NOT NULL",
    "SELECT region, count(*), max(id) FROM accounts GROUP BY region ORDER BY 2 DESC",
    "CREATE TABLE things (id int); INSERT INTO things (id) VALUES (1); SELECT id FROM things",
    'CREATE TABLE "NewThing" ("ID" integer); COMMENT ON COLUMN "NewThing"."ID" IS \'test\'',
    "ALTER TABLE accounts ADD COLUMN note text; SELECT note FROM accounts WHERE note IS NULL",
    "ALTER TABLE accounts ADD COLUMN note text; SELECT a.note FROM accounts a",
    "CREATE TABLE temp_notes(msg text); SELECT t.msg FROM temp_notes t",
])
def test_applicable_to_rehearsal(sql, toy_profile):
    tables = toy_profile["tables"]
    pristine = deepcopy(tables)
    statements = split_statements(sql, raw=True)
    assert statements and all(not s.parse_error for s in statements)
    assert unsupported_statement(statements, tables) is None
    assert tables == pristine


@pytest.mark.parametrize("sql", [
    "CREATE TEMP TABLE t (id int)",
    "CREATE TABLE t (v text) INHERITS (accounts)",
    "CREATE TABLE t AS SELECT * FROM accounts",
    "CREATE TABLE t (LIKE accounts INCLUDING ALL)",
    "CREATE TABLE t (v text DEFAULT my_fn())",
    "CREATE TABLE t (id int GENERATED ALWAYS AS IDENTITY (SEQUENCE NAME x))",
    "CREATE TABLE t (id int REFERENCES missing(id))",
    "CREATE TABLE t (id int REFERENCES accounts(id) ON DELETE CASCADE)",
    "CREATE TABLE t (v other.custom_type)",
    "CREATE TABLE pg_catalog.t (id int)",
    "CREATE TABLE t (id int) TABLESPACE ts",
    "CREATE TABLE accounts (id int)",
    "CREATE TABLE IF NOT EXISTS t (id int)",
    "INSERT INTO accounts SELECT 1, 'a', 'b'",
    "INSERT INTO accounts VALUES (9, 'a', 'b') ON CONFLICT DO NOTHING",
    "INSERT INTO accounts VALUES (9, 'a', 'b') ON CONFLICT (id) DO UPDATE SET email = 'a'",
    "INSERT INTO accounts VALUES (1, fn(), NULL)",
    "INSERT INTO accounts VALUES (1, 'a'::my_type, NULL)",
    "INSERT INTO accounts VALUES (1, 'a', NULL) RETURNING id",
    "INSERT INTO absent VALUES (1)",
    "INSERT INTO mv_totals VALUES (1)",
    "INSERT INTO accounts VALUES ((SELECT id FROM accounts LIMIT 1), 'email', NULL)",
    "WITH gone AS (DELETE FROM accounts RETURNING id) INSERT INTO invoices(id) SELECT id FROM gone",
    "COMMENT ON TABLE missing IS 'x'",
    "COMMENT ON COLUMN pg_catalog.pg_class.relname IS 'x'",
    "COMMENT ON DATABASE postgres IS 'x'",
    "ALTER TABLE accounts ALTER COLUMN email SET DEFAULT danger()",
    "ALTER TABLE invoices ADD CONSTRAINT money CHECK(check_money(cents))",
    "ALTER TABLE invoices ADD FOREIGN KEY(account_id) REFERENCES accounts ON DELETE SET NULL",
    "ALTER TABLE invoices ADD FOREIGN KEY(account_id) REFERENCES accounts ON UPDATE CASCADE",
    "ALTER TABLE accounts ADD CONSTRAINT email_key UNIQUE USING INDEX external_index",
    "ALTER TABLE accounts DROP CONSTRAINT accounts_pkey",
    "SELECT * FROM accounts",
    "SELECT a.* FROM accounts a",
    "SELECT a FROM accounts a",
    "SELECT a.unknown_field FROM accounts a",
    "SELECT a.id FROM accounts a WHERE a.looks_like_a_field",
    "SELECT a.email FROM accounts a(other_field)",
    "SELECT email INTO new_table FROM accounts",
    "SELECT id FROM accounts WHERE my_fn(email)",
    "SELECT id FROM accounts WHERE id OPERATOR(other.=) 1",
    "SELECT id FROM accounts ORDER BY id USING OPERATOR(other.>)",
    "SELECT id FROM accounts LIMIT my_fn()",
    "SELECT id FROM accounts FOR UPDATE",
    "SELECT id FROM other.accounts",
    "SELECT id FROM pg_catalog.pg_class",
    "SELECT a.id FROM accounts a JOIN invoices i ON a.id=i.account_id",
    "SELECT id FROM accounts WHERE id IN (SELECT id FROM invoices)",
    "SELECT public.count(*) FROM accounts",
    "SELECT set_config('search_path','other',false)",
    "SELECT COUNT(*) FROM accounts WHERE id = 1; SET search_path=other",
    "DELETE FROM invoices WHERE status LIKE 'x%'",
    "UPDATE invoices SET status = now()",
])
def test_rejected_before_execution(sql, toy_profile):
    statements = split_statements(sql, raw=True)
    assert statements and all(not s.parse_error for s in statements)
    assert unsupported_statement(statements, toy_profile["tables"]) is statements[-1]


def test_new_objects_are_scoped_to_one_batch(toy_profile):
    tables = toy_profile["tables"]
    create, insert = split_statements("CREATE TABLE t(id integer); INSERT INTO t VALUES (1)", raw=True)
    assert unsupported_statement([create, insert], tables) is None
    assert unsupported_statement([insert], tables) is insert
    assert unsupported_statement([insert, create], tables) is insert
    assert unsupported_statement([create, create], tables) is create
