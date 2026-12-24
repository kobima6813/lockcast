"""Trusted check can initialize new columns using tests on existing values."""
import os

import pytest

from lockcast.engine import Engine, Options, Policy
from lockcast.gate import Gate
from lockcast.notwin import check
from lockcast.pgconn import connect, server_version_num

ADD = "ALTER TABLE accounts ADD COLUMN ready boolean;"
FILL = ADD + " UPDATE accounts SET ready = (region IS NULL);"
DSN = os.getenv("LOCKCAST_TEST_DSN")


@pytest.mark.parametrize("fill", [
    "UPDATE accounts SET ready=(region IS NULL)",
    "UPDATE accounts SET ready=region IS NOT NULL WHERE id < 10",
    "UPDATE accounts a SET ready=NOT (a.email IS NULL OR a.region IS NULL)",
    "UPDATE accounts SET ready=(public.accounts.region IS NULL) IS FALSE",
    "UPDATE accounts SET ready=COALESCE(region IS NULL, FALSE)",
    "UPDATE accounts SET ready=CASE WHEN region IS NULL THEN true ELSE false END",
    "ANALYZE accounts; UPDATE accounts SET ready=(region IS NULL AND id IS NOT NULL)",
])
def test_developer_initial_fill_expressions(toy_profile, fill):
    proposal = [("m.sql", ADD + fill)]
    report = check(toy_profile, proposal)
    file, = report.files
    assert report.verdict == file.lock_verdict == "safe"
    risk, = file.risks
    assert risk.code == "new-column-initialization" and risk.category == "update-advisory"
    assert any(f.level == "warn" and f.code == risk.code for f in file.findings)
    assert check(toy_profile, proposal, strict_updates=True).verdict != "safe"


@pytest.mark.parametrize("sql", [
    ADD + "UPDATE accounts SET region = (region IS NULL)",
    ADD + "UPDATE accounts SET region='overwritten', ready = (region IS NULL)",
    ADD + "UPDATE accounts SET region=COALESCE(region,'lost') WHERE id<10",
    ADD + "UPDATE accounts SET ready=unreviewed() IS NULL",
    ADD + "UPDATE accounts SET ready=(SELECT true) IS NULL",
    ADD + "UPDATE accounts SET ready=(region::text IS NULL)",
    ADD + "UPDATE accounts SET ready=COALESCE(true, unreviewed())",
    ADD + "UPDATE accounts SET ready=CASE WHEN true THEN false ELSE unreviewed() END",
    ADD + "UPDATE accounts SET ready=CASE WHEN unreviewed() THEN true ELSE false END",
    ADD + "UPDATE accounts SET ready=CASE region WHEN 'x' THEN true ELSE false END",
    ADD + "UPDATE accounts SET ready=(unrelated.region IS NULL)",
    ADD + "UPDATE accounts SET ready=(ready IS NULL)",
    FILL + "UPDATE accounts SET ready=(email IS NOT NULL)",
    FILL + "DELETE FROM accounts",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS ready boolean; UPDATE accounts SET ready=(email IS NULL)",
])
def test_no_exception_for_overwrites_hidden_effects_or_missing_evidence(toy_profile, sql):
    assert check(toy_profile, [("m.sql", sql)]).verdict != "safe"


def test_custom_type_and_trigger_require_review(toy_profile):
    cols = toy_profile["tables"]["public.accounts"]["columns"]
    region = next(c for c in cols if c["name"] == "region")
    region["typqual"] = "app.text"
    assert check(toy_profile, [("m.sql", FILL)]).verdict != "safe"
    region["typqual"] = "pg_catalog.text"
    toy_profile["schema"]["post_data"] = "CREATE TRIGGER t AFTER UPDATE ON accounts EXECUTE FUNCTION mutate()"
    assert check(toy_profile, [("m.sql", FILL)]).verdict != "safe"


@pytest.mark.skipif(not DSN, reason="needs a disposable PostgreSQL instance")
def test_first_fill_is_advisory_only_for_trusted_check(toy_profile):
    with connect(DSN) as admin:
        toy_profile["server_version_num"] = server_version_num(admin)
    toy_profile["tables"] = {"public.accounts": toy_profile["tables"]["public.accounts"]}
    toy_profile["schema"] = {
        "pre_data": "CREATE TABLE accounts(id bigint PRIMARY KEY, email text NOT NULL, region text);",
        "post_data": "",
    }
    opts = Options(speed_factor=1, repeats=1, pace=False, manage_server=False, fix=False, policy=Policy(max_block_s=10))
    report = Engine(toy_profile, DSN, opts).check([("m.sql", FILL)])
    assert report.verdict == "safe" and report.twin["steps"]
    assert any(f.level == "warn" and f.code == "new-column-initialization" for f in report.files[0].findings)
    gate = Gate(toy_profile, DSN, budget=10)(FILL)
    assert gate["decision"] == "block" and gate["verdict"] == "dangerous"


def test_boolean_column_null_test_in_same_file(toy_profile):
    users = toy_profile["tables"].pop("public.accounts")
    users["name"] = "users"
    users["columns"].append(dict(users["columns"][2], name="verified", typname="bool", type="boolean",
                                 typqual="pg_catalog.bool", category="B"))
    toy_profile["tables"] = {"public.users": users}
    sql = "ALTER TABLE users ADD COLUMN verified2 boolean; UPDATE users SET verified2 = (verified IS NULL);"
    report = check(toy_profile, [("example.sql", sql)])
    assert report.verdict == "safe"
    assert any(f.code == "new-column-initialization" and f.level == "warn" for f in report.files[0].findings)
    overwrite = sql.replace("SET verified2", "SET verified")
    assert check(toy_profile, [("overwrite.sql", overwrite)]).verdict == "dangerous"
