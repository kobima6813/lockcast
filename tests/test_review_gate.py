"""Regression matrix for application compatibility, implicit writes and agent evidence."""
import os

import pytest

from lockcast.append_review import _plain_default
from lockcast.gate import Gate
from lockcast.notwin import check
from lockcast.pgconn import connect, scalar
from lockcast.report import render_markdown, render_text

DSN = os.getenv("LOCKCAST_TEST_DSN")


@pytest.mark.parametrize(("sql", "code"), [
    ('ALTER TABLE "public"."accounts" RENAME TO old_accounts', "rename-table"),
    ('ALTER TABLE accounts RENAME COLUMN email TO old_email', "rename-column"),
    ('ALTER TABLE accounts RENAME email TO "Old email"', "rename-column"),
])
def test_developer_rename_warns_without_loss(sql, code, toy_profile):
    result = check(toy_profile, [("name.sql", sql)])
    file, = result.files
    risk, = file.risks
    assert risk.category == "application-compatibility" and risk.code == code
    assert file.lock_verdict == result.verdict == "safe"
    assert any(f.level == "warn" and f.code == risk.category for f in file.findings)
    for render in (render_markdown, render_text):
        assert "running applications" in render(result)
        assert "Data loss risk" not in render(result)


def test_rename_does_not_mask_earlier_delete(toy_profile):
    sql = "DELETE FROM accounts; ALTER TABLE accounts RENAME TO old_accounts"
    f, = check(toy_profile, [("mixed.sql", sql)]).files
    assert f.verdict == "dangerous"
    assert [(r.category, r.statement) for r in f.risks] == [("data-loss", 1), ("application-compatibility", 2)]
    assert not f.alternative


@pytest.mark.parametrize("sql", ["'foo'::text", "false", "current_timestamp", "pg_catalog.now()",
                                 "nextval('public.orders_id_seq'::regclass)", "gen_random_uuid()"])
def test_supported_implicit_defaults(sql):
    assert _plain_default(sql)


@pytest.mark.parametrize("sql", ["danger()", "public.now()", "nextval(fn())", "my_schema.gen_random_uuid()",
                                 "f()::text", "now() + public.bump()", "invalid!", "1; SELECT true"])
def test_unmodeled_defaults(sql):
    assert not _plain_default(sql)


@pytest.mark.parametrize("effect", ["trigger", "rule", "default", "index", "column", "generated", "check"])
def test_appends_with_schema_code_block_before_rehearsal(toy_profile, monkeypatch, effect):
    def forbidden(*args, **kwargs):
        pytest.fail("profile-dependent append reached the engine")
    monkeypatch.setattr("lockcast.gate.Engine", forbidden)
    accounts = toy_profile["tables"]["public.accounts"]
    if effect == "trigger":
        toy_profile["schema"]["post_data"] = "CREATE TRIGGER purge BEFORE INSERT ON accounts EXECUTE FUNCTION erase()"
    if effect == "rule":
        toy_profile["schema"]["post_data"] = "CREATE RULE clean AS ON INSERT TO accounts DO DELETE FROM invoices"
    if effect == "check":
        toy_profile["schema"]["post_data"] = "ALTER TABLE accounts ADD CHECK (public.modify(email))"
    if effect == "default":
        accounts["columns"][-1]["default"] = "public.erase()"
    if effect == "index":
        accounts["indexes"][0]["has_expr"] = True
    if effect == "column":
        accounts["columns"][1]["typqual"] = "public.custom"
    if effect == "generated":
        accounts["columns"][-1]["generated"] = "s"
    result = Gate(toy_profile, "scratch")("INSERT INTO accounts(id, email) VALUES (1700, 'new')")
    assert result["decision"] == "block" and result["verdict"] == "unverified"
    assert result["reason_code"] == "unsupported-sql" and result["rehearsal"] == "not-run"
    assert "Unsupported" in result["next_step"] and not result["risks"]


@pytest.mark.parametrize("sql", ["SELECT * FROM accounts", "CREATE TABLE t AS SELECT 1", "INSERT INTO accounts SELECT 1"])
def test_unsupported_form_distinct_from_loss(toy_profile, sql):
    d = Gate(toy_profile, "unused")(sql)
    assert d["decision"] == "block" and d["reason_code"] == "unsupported-sql"
    assert d["risks"] == [] and "Unsupported" in d["next_step"]


@pytest.fixture
def shop(toy_profile):
    if not DSN:
        pytest.skip("requires a disposable LOCKCAST_TEST_DSN")
    with connect(DSN) as admin:
        toy_profile["server_version_num"] = int(scalar(admin, "SHOW server_version_num"))
    toy_profile["tables"] = {"public.accounts": toy_profile["tables"]["public.accounts"]}
    toy_profile["schema"] = {
        "pre_data": "CREATE TABLE accounts(id bigint NOT NULL, email text NOT NULL, region text);",
        "post_data": "ALTER TABLE accounts ADD PRIMARY KEY(id);",
    }
    return toy_profile


def test_real_additive_batch_and_loss_after_create(shop):
    gate = Gate(shop, DSN, budget=10)
    sql = """
        CREATE TABLE notes(id bigserial PRIMARY KEY, msg text);
        INSERT INTO notes(msg) VALUES ('ok');
        COMMENT ON TABLE accounts IS 'Billing';
        ALTER TABLE accounts ALTER COLUMN region SET DEFAULT 'eu';
        INSERT INTO accounts(id, email) VALUES (1800, 'new@example.com');
        SELECT a.id, a.email FROM accounts a WHERE a.id > 0 ORDER BY id LIMIT 2;
    """
    d = gate(sql)
    assert d["decision"] == "allow" and d["rehearsal"] == "measured" and not d["risks"], d
    d = gate("CREATE TABLE notes(id int); DELETE FROM accounts WHERE 1=1;")
    assert d["decision"] == "block" and d["verdict"] == "dangerous", d


def test_real_uniqueness_and_lock_explanations(shop):
    proposed = "ALTER TABLE accounts ADD CONSTRAINT one_email UNIQUE(email)"
    result = Gate(shop, DSN, budget=10)(proposed)
    assert result["decision"] == "allow" and result["rehearsal"] == "measured", result
    assert "unique" in result["next_step"].lower()
    slow = Gate(shop, DSN, budget=0)(proposed)
    assert slow["decision"] == "block" and "lock budget" in slow["next_step"], slow
    assert slow["verdict"] == "dangerous" and not slow["risks"]
    dup = Gate(shop, DSN, budget=10)("ALTER TABLE accounts ADD UNIQUE(region)")
    assert dup["decision"] == "block" and "duplicate" in dup["next_step"].lower(), dup
    assert not dup["risks"]


def test_real_rename_and_empty_table(shop):
    gate = Gate(shop, DSN, budget=10)
    for sql in ("ALTER TABLE accounts RENAME TO retired", "ALTER TABLE accounts RENAME email TO retired"):
        result = gate(sql)
        assert result["decision"] == "block" and result["verdict"] == "unverified", result
        assert result["risks"][0]["category"] == "application-compatibility"
        assert "Human review" in result["next_step"] and result["lock_verdict"] == "safe"
    shop["tables"]["public.accounts"]["rows"] = 0
    result = gate("DROP TABLE accounts")
    assert result["decision"] == "block" and result["verdict"] == "dangerous", result
    assert result["alternative"]["requires_human_review"] and not result["alternative"]["equivalent"]
    assert "running applications" in result["alternative"]["compatibility_warning"]
