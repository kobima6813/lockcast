"""Measured agent decisions on disposable synthetic twins only."""
import json
import os

import pytest

from lockcast.engine import Engine, Options, Policy
from lockcast.gate import Gate
from lockcast.pgconn import connect, scalar

DSN = os.getenv("LOCKCAST_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="requires a disposable LOCKCAST_TEST_DSN")


@pytest.fixture
def shop(toy_profile):
    with connect(DSN) as admin:
        toy_profile["server_version_num"] = int(scalar(admin, "SHOW server_version_num"))
    toy_profile["tables"] = {"public.accounts": toy_profile["tables"]["public.accounts"]}
    toy_profile["schema"] = {
        "pre_data": "CREATE TABLE accounts(id bigint NOT NULL, email text NOT NULL, region text);",
        "post_data": "ALTER TABLE accounts ADD PRIMARY KEY(id);",
    }
    return toy_profile


@pytest.mark.parametrize("sql", [
    "DROP TABLE accounts", "ALTER TABLE accounts DROP COLUMN email", "TRUNCATE accounts",
    "DELETE FROM accounts WHERE true", "UPDATE accounts SET region = NULL",
    "ALTER TABLE accounts ALTER COLUMN email TYPE varchar(5) USING email::varchar(5)",
])
def test_measured_data_block_and_separate_rehearsal(shop, sql):
    response = Gate(shop, DSN, budget=10)(sql)
    assert response["decision"] == "block" and response["verdict"] == "dangerous", response
    assert response["rehearsal"] == "measured" and response["lock_verdict"] == "safe"
    step = response["alternative"]
    assert step["status"] == "rehearsed" and step["equivalent"] is False, response
    assert step["existing_data_match"] is True and step["twin_sizes"] >= 1
    assert "schema_identical" not in step and "verified" not in str(step)
    assert "hist" not in json.dumps(response) and "pre_data" not in str(response)


def test_agent_safe_and_over_budget(shop):
    gate = Gate(shop, DSN, budget=10)
    for sql in ("ALTER TABLE accounts ADD COLUMN note text", "CREATE INDEX CONCURRENTLY i ON accounts (id)"):
        result = gate(sql)
        assert result["decision"] == "allow" and not result["risks"], result
        assert result["rehearsal"] == "measured"
    # A zero cap forces the ordinary write-blocking index over budget.
    result = Gate(shop, DSN, budget=0)("CREATE INDEX i ON accounts (email)")
    assert result["decision"] == "block" and result["lock_verdict"] == "dangerous", result
    assert not result["risks"] and result["stalls"]
    alt = result["alternative"]
    assert alt and alt["status"] == "verified" and alt["equivalent"] and "CONCURRENTLY" in alt["sql"], result


def test_name_collision_rejects_step_without_changing_block(shop):
    shop["schema"]["post_data"] += "ALTER TABLE accounts ADD COLUMN lockcast_retired_at timestamptz;"
    result = Gate(shop, DSN, budget=10)("DELETE FROM accounts;")
    assert result["decision"] == "block" and result["verdict"] == "dangerous"
    assert result["alternative"]["status"] == "rejected", result
    assert "sql" not in result["alternative"] and "alternative_sql" not in result["risks"][0]


def test_mixed_errors_and_bodies_on_real_twin(shop):
    for sql, verdict in [("SELEC 1; DROP TABLE accounts;", "fails"),
                         ("DO $$ BEGIN DELETE FROM accounts; END $$;", "dangerous"),
                         ("CREATE FUNCTION f() RETURNS void LANGUAGE SQL AS $$DELETE FROM accounts$$;", "dangerous"),
                         ("ALTER TABLE accounts ADD COLUMN note text; DELETE FROM accounts;", "dangerous")]:
        report = Engine(shop, DSN, Options(fix=False, repeats=1, pace=False, manage_server=False,
                                           policy=Policy(max_block_s=10))).check([("m.sql", sql)])
        assert report.verdict == report.verdict_strict == verdict
        assert report.files[0].risks and report.files[0].fix is None
        assert "profile" not in report.to_dict()["policy"]


def test_trigger_write_is_an_independent_signal(shop):
    shop["schema"]["post_data"] += """
        CREATE TABLE commands (id bigint);
        CREATE FUNCTION purge() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN DELETE FROM accounts; RETURN NEW; END $$;
        CREATE TRIGGER purge AFTER INSERT ON commands FOR EACH ROW EXECUTE FUNCTION purge();
    """
    options = Options(fix=False, repeats=1, manage_server=False, pace=False, policy=Policy(max_block_s=10))
    report = Engine(shop, DSN, options).check([("m.sql", "INSERT INTO commands VALUES (1)")])
    assert report.verdict == "dangerous"
    assert any(r.code == "observed-write" and r.table == "public.accounts" for r in report.files[0].risks)
