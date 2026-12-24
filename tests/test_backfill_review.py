"""Only one atomic, literal initialization in a trusted migration is exempt."""
import os

import pytest

from lockcast.backfill import table_effects
from lockcast.engine import Engine, Options, Policy
from lockcast.notwin import check
from lockcast.pgconn import connect, scalar


ADD = "ALTER TABLE accounts ADD COLUMN verified2 boolean;"
FILL = "UPDATE accounts SET verified2 = false;"
PAIR = ADD + FILL
DSN = os.getenv("LOCKCAST_TEST_DSN")


@pytest.mark.parametrize("sql", [
    PAIR,
    f"BEGIN; {PAIR} COMMIT;",
    f"START TRANSACTION; {PAIR} COMMIT;",
    "ALTER TABLE public.accounts ADD COLUMN \"Ready\" integer NULL, ADD COLUMN note text;"
    "UPDATE public.accounts SET \"Ready\" = 0, note = 'pending';",
])
def test_only_new_columns_preserve_lock_verdict(toy_profile, sql):
    report = check(toy_profile, [("migration.sql", sql)])
    f, = report.files
    assert report.verdict == f.verdict == f.lock_verdict == "safe"
    assert not f.risks and any(x.code == "new-column-initialization" for x in f.findings)
    assert any(e.blocks == "row-write" for e in f.episodes)


@pytest.mark.parametrize("sql", [
    FILL,
    FILL + ADD,
    "ALTER TABLE IF EXISTS accounts ADD COLUMN verified2 boolean;" + FILL,
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS verified2 boolean;" + FILL,
    "ALTER TABLE accounts ADD COLUMN email text; UPDATE accounts SET email='';",
    "ALTER TABLE accounts ADD COLUMN verified2 boolean DEFAULT true;" + FILL,
    "ALTER TABLE accounts ADD COLUMN verified2 public.some_domain;" + FILL,
    "ALTER TABLE accounts ADD COLUMN verified2 boolean GENERATED ALWAYS AS (id > 0) STORED;" + FILL,
    "ALTER TABLE accounts ADD COLUMN verified2 boolean, DROP COLUMN region;" + FILL,
    ADD + "UPDATE accounts SET verified2=false, email='lost';",
    ADD + "UPDATE accounts SET region=NULL;",
    ADD + "UPDATE accounts SET verified2=(SELECT true);",
    ADD + "UPDATE accounts SET verified2=random() < 0.5;",
    ADD + "UPDATE accounts SET verified2=false FROM invoices;",
    ADD + "WITH d AS (DELETE FROM invoices) " + FILL,
    ADD + "UPDATE accounts SET verified2=false RETURNING *;",
    ADD + "UPDATE invoices SET verified2 = false;",
    ADD + "UPDATE elsewhere.accounts SET verified2 = false;",
    ADD + 'UPDATE accounts SET "Verified2" = false;',
    PAIR + FILL,
    ADD + "INSERT INTO accounts (verified2) VALUES (true);" + FILL,
    ADD + "SET search_path = elsewhere;" + FILL,
    ADD + "ALTER TABLE accounts RENAME TO old_accounts;" + FILL,
    f"BEGIN; {ADD} COMMIT; {FILL}",
    f"BEGIN; SAVEPOINT a; {ADD} ROLLBACK TO a; {FILL} COMMIT;",
    "-- +goose NO TRANSACTION\n" + PAIR,
])
def test_no_exemption_for_unknown_or_previous_values(toy_profile, sql):
    report = check(toy_profile, [("m.sql", sql)])
    assert report.verdict == "dangerous"
    assert any(r.code == "update-all" for r in report.files[0].risks)


def test_no_exemption_across_transactions_or_multiple_files(toy_profile):
    for files, tx in [
        ([("a.sql", PAIR)], "statement"),
        ([("a.sql", ADD), ("b.sql", FILL)], "auto"),
        ([("a.sql", "SET search_path = elsewhere;"), ("b.sql", PAIR)], "file"),
    ]:
        f = check(toy_profile, files, tx_mode=tx).files[-1]
        assert f.verdict == "dangerous" and any(r.code == "update-all" for r in f.risks)


@pytest.mark.parametrize("ddl", [
    "CREATE TRIGGER rewrite BEFORE UPDATE ON public.accounts FOR EACH ROW EXECUTE FUNCTION redact();",
    "CREATE RULE rewrite AS ON UPDATE TO accounts DO ALSO DELETE FROM invoices;",
    "CREATE POLICY active ON public.accounts USING (allowed(id));",
    "CREATE EVENT TRIGGER trap ON ddl_command_start EXECUTE FUNCTION run_sql();",
    "CREATE TABLE extension () INHERITS (public.accounts);",
    "ALTER TABLE public.child INHERIT public.accounts;",
    "ALTER TABLE public.accounts INHERIT base;",
    "ALTER TABLE public.accounts ATTACH PARTITION child FOR VALUES FROM (1) TO (2);",
    "ALTER TABLE public.accounts ADD CONSTRAINT valid_addr CHECK (shop.valid(email));",
    "CREATE TABLE accounts (email text CHECK (public.lower(email) <> ''));",
    "SELEC 1;",
])
def test_schema_side_effects_keep_the_block(toy_profile, ddl):
    toy_profile["schema"]["post_data"] = ddl
    assert table_effects(toy_profile, "public.accounts")
    assert check(toy_profile, [("m.sql", PAIR)]).verdict == "dangerous"


def test_distinct_namespaces_and_metadata(toy_profile):
    toy_profile["schema"]["post_data"] = """
        CREATE TRIGGER rewrite AFTER INSERT ON other.accounts EXECUTE FUNCTION redact();
        CREATE TABLE child () INHERITS (other.accounts);
        ALTER TABLE public.accounts ADD CONSTRAINT email_nonempty CHECK (pg_catalog.length(lower(email)) > 0);
        ALTER TABLE other.accounts ADD CONSTRAINT valid_addr CHECK (shop.valid(email));
    """
    assert not table_effects(toy_profile, "public.accounts")
    toy_profile["tables"]["other.accounts"] = {**toy_profile["tables"]["public.accounts"], "schema": "other"}
    assert table_effects(toy_profile, "other.accounts")
    assert check(toy_profile, [("m.sql", PAIR)]).verdict == "dangerous"  # ambiguous unqualified name
    toy_profile["tables"]["public.invoices"]["partition_of"] = "public.accounts"
    assert table_effects(toy_profile, "public.accounts")
    assert table_effects(toy_profile, "public.invoices")
    assert table_effects(toy_profile, "public.missing")
    assert table_effects(toy_profile, "public.mv_totals")


def test_long_backfill_still_blocks(toy_profile):
    toy_profile["tables"]["public.accounts"]["heap_bytes"] = 1 << 30
    f, = check(toy_profile, [("m.sql", PAIR)]).files
    assert f.verdict == f.lock_verdict == "dangerous"
    assert not f.risks and any(x.code == "blocks" for x in f.findings)


@pytest.mark.skipif(not DSN, reason="requires a disposable LOCKCAST_TEST_DSN")
@pytest.mark.parametrize(("raw", "trigger"), [(False, False), (True, False), (False, True)])
def test_rehearsed_initialization_and_same_table_trigger(toy_profile, raw, trigger):
    with connect(DSN) as c:
        toy_profile["server_version_num"] = int(scalar(c, "SHOW server_version_num"))
    toy_profile["tables"] = {"public.accounts": toy_profile["tables"]["public.accounts"]}
    toy_profile["schema"] = {
        "pre_data": "CREATE TABLE accounts(id bigint PRIMARY KEY, email text NOT NULL, region text);",
        "post_data": """
            CREATE FUNCTION overwrite() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN NEW.email := ''; RETURN NEW; END $$;
            CREATE TRIGGER overwrite BEFORE UPDATE ON accounts FOR EACH ROW EXECUTE FUNCTION overwrite();
        """ if trigger else "",
    }
    opts = Options(raw_sql=raw, manage_server=False, fix=False, repeats=1, pace=False, policy=Policy(max_block_s=10))
    report = Engine(toy_profile, DSN, opts).check([("migration.sql", PAIR)])
    f, = report.files
    assert f.lock_verdict == "safe" and f.statements[-1].tuples_prod["public.accounts"]["locked_rows"] > 0
    if raw or trigger:
        assert report.verdict == "dangerous" and any(r.code == "update-all" for r in f.risks)
    else:
        assert report.verdict == report.verdict_strict == "safe" and not f.risks
