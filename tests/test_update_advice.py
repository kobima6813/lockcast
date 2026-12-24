"""Developer UPDATE advisories never override lock, failure or agent decisions."""
from __future__ import annotations

import os

import pytest

from lockcast.engine import Engine, Options, Policy
from lockcast.notwin import check
from lockcast.pgconn import connect, scalar
from lockcast.report import render_markdown, render_text

ADD = "ALTER TABLE accounts ADD COLUMN ready boolean;"
FILL = "UPDATE accounts SET ready = false;"
SCOPED = "UPDATE accounts SET region='closed' WHERE id < 100;"
SPLIT = ADD + " COMMIT;" + FILL
STATS = ADD + " ANALYZE accounts;" + FILL
COPY = "ALTER TABLE accounts ADD COLUMN second text; UPDATE accounts SET second=email;"
PARTIAL = ADD + "UPDATE accounts SET ready=false WHERE id < 10;"
DSN = os.getenv("LOCKCAST_TEST_DSN")


@pytest.mark.parametrize(("sql", "code"), [
    (SCOPED, "scoped-update"),
    ("UPDATE accounts SET region = 'closed' WHERE 100 > id", "scoped-update"),
    ("UPDATE accounts SET region = NULL WHERE id IN (2, 3)", "scoped-update"),
    ("UPDATE accounts a SET region = email WHERE a.id BETWEEN 3 AND 6 AND a.region IS NULL", "scoped-update"),
    ("UPDATE accounts SET region = region || 'x' WHERE region IS NOT NULL", "scoped-update"),
    (SPLIT, "cross-commit-initialization"),
    (STATS, "new-column-initialization"),
    (COPY, "new-column-initialization"),
    (PARTIAL, "new-column-initialization"),
    ('ALTER TABLE public.accounts ADD COLUMN "Alias" text; COMMENT ON COLUMN accounts."Alias" IS \'copy\';'
     'UPDATE accounts a SET "Alias"=a.email WHERE a.id>9;', "new-column-initialization"),
    ("BEGIN;" + ADD + "ANALYZE accounts;" + FILL + "COMMIT;", "new-column-initialization"),
    ("ALTER TABLE accounts ADD COLUMN n bigint; UPDATE accounts SET n=id+1", "new-column-initialization"),
    ("ALTER TABLE accounts ADD COLUMN mirror text, ADD COLUMN x int;"
     "UPDATE accounts SET mirror=email, x=1 WHERE id=15", "new-column-initialization"),
])
def test_ordinary_writes_warn_without_overriding_verdict(toy_profile, sql, code):
    report = check(toy_profile, [("init.sql", sql)])
    file, = report.files
    assert report.verdict == file.lock_verdict == "safe"
    assert file.alternative is None and file.fix is None
    risk, = file.risks
    assert risk.code == code and risk.category == "update-advisory"
    assert any(f.code == code and f.level == "warn" for f in file.findings)
    for render in (render_text, render_markdown):
        text = render(report)
        assert "review update" in text.lower()
        assert risk.message in text and "Safe rewrite" not in text
        if sql == SPLIT:
            assert "Concurrent writes" in text


@pytest.mark.parametrize(("sql", "strict"), [
    (SCOPED, "unverified"), (SPLIT, "dangerous"), (STATS, "dangerous"),
    (COPY, "dangerous"), (PARTIAL, "unverified"), (ADD + FILL, "safe"),
])
def test_opt_in_preserves_previous_policy(toy_profile, sql, strict):
    assert check(toy_profile, [("f", sql)], strict_updates=False).verdict == "safe"
    assert check(toy_profile, [("f", sql)], strict_updates=True).verdict == strict


@pytest.mark.parametrize("sql", [
    ADD + "UPDATE accounts SET region=NULL",
    ADD + "UPDATE accounts SET region=NULL WHERE 1=1",
    ADD + "UPDATE accounts SET region=NULL WHERE id=1 OR TRUE",
    ADD + "UPDATE accounts SET ready=false, email=''",
    ADD + "UPDATE accounts SET ready=false FROM invoices",
    ADD + "COMMIT; UPDATE accounts SET email='';",
    ADD + "ROLLBACK;" + FILL,
    PARTIAL + FILL,
    COPY + "UPDATE accounts SET second='changed'",
    SCOPED + "TRUNCATE accounts",
    "UPDATE accounts SET region = 'X' WHERE id IN (1,2); DELETE FROM accounts;",
    "WITH erased AS (DELETE FROM invoices RETURNING *) UPDATE accounts SET region='x' WHERE id=1",
    "ALTER TABLE accounts ADD COLUMN IF NOT EXISTS ready boolean; ANALYZE accounts;" + FILL,
    "UPDATE accounts SET email='' WHERE id=id",
    "UPDATE accounts SET email='' WHERE id IS NOT NULL",
    "UPDATE accounts SET email='' WHERE 1+1=2",
    "UPDATE accounts SET email=unreviewed() WHERE id=1",
    "UPDATE accounts SET email='' WHERE id=1 OR id<>1",
    "UPDATE accounts SET email='' WHERE 10=10 OR id=1",
    "UPDATE accounts SET region='x' WHERE id IN (SELECT id FROM invoices)",
    "UPDATE accounts SET region='x' WHERE id=1; SELECT bad_function()",
    "UPDATE accounts SET region='x' WHERE id=1; SELEC 1",
])
def test_danger_and_missing_evidence_still_stop(toy_profile, sql):
    assert check(toy_profile, [("m.sql", sql)]).verdict != "safe"


def test_key_and_boolean_predicate_effects_require_review(toy_profile):
    toy_profile["tables"]["public.invoices"]["constraints"].append({
        "ref_table": "public.accounts", "ref_cols": ["id"], "def": "REFERENCES accounts(id) ON UPDATE CASCADE",
    })
    toy_profile["tables"]["public.accounts"]["columns"].append({"name": "active", "typname": "bool", "notnull": True})
    for sql in ("UPDATE accounts SET id=id+1 WHERE id=10",
                "UPDATE accounts SET region='closed' WHERE id IS DISTINCT FROM NULL",
                "UPDATE accounts SET region='closed' WHERE active IS NOT UNKNOWN"):
        assert check(toy_profile, [("m.sql", sql)]).verdict == "unverified"
    assert check(toy_profile, [("m.sql", SCOPED)]).verdict == "safe"


@pytest.mark.parametrize("sql", [SCOPED, COPY, PARTIAL, STATS, SPLIT])
def test_same_table_trigger_still_stops_advice(toy_profile, sql):
    toy_profile["schema"]["post_data"] = "CREATE TRIGGER t AFTER UPDATE ON accounts EXECUTE FUNCTION mutate()"
    assert check(toy_profile, [("m.sql", sql)]).verdict != "safe"


def test_lock_budget_survives_all_advisories(toy_profile):
    toy_profile["tables"]["public.accounts"]["heap_bytes"] = 1 << 30
    for sql in (SCOPED, COPY, PARTIAL, STATS, SPLIT):
        f, = check(toy_profile, [("m.sql", sql)]).files
        assert f.lock_verdict == f.verdict == "dangerous"
        assert any(m.code == "blocks" for m in f.findings)


@pytest.mark.skipif(not DSN, reason="requires a disposable LOCKCAST_TEST_DSN")
@pytest.mark.parametrize("sql", [SCOPED, COPY, PARTIAL, STATS, SPLIT])
def test_real_advisories_do_not_apply_to_gate_or_strict_mode(sql, toy_profile):
    with connect(DSN) as c:
        toy_profile["server_version_num"] = int(scalar(c, "SHOW server_version_num"))
    toy_profile["tables"] = {"public.accounts": toy_profile["tables"]["public.accounts"]}
    toy_profile["schema"] = {
        "pre_data": "CREATE TABLE accounts(id bigint PRIMARY KEY, email text NOT NULL, region text);",
        "post_data": "",
    }
    for raw, strict in [(False, False), (False, True), (True, False)]:
        opts = Options(raw_sql=raw, strict_updates=strict, manage_server=False, fix=False,
                       repeats=1, pace=False, policy=Policy(max_block_s=10), speed_factor=1)
        report = Engine(toy_profile, DSN, opts).check([("migration.sql", sql)])
        f, = report.files
        assert f.lock_verdict == "safe" and not f.error
        if raw or strict:
            assert report.verdict in ("dangerous", "unverified")
            assert all(r.category != "update-advisory" for r in f.risks)
        else:
            assert report.verdict == report.verdict_strict == "safe"
            assert f.risks[0].category == "update-advisory"
