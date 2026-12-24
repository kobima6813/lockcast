"""Schema verification belongs to the operator. No agent-supplied query reaches its DSN."""
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from lockcast import schema_check
from lockcast.gate import Engine, Gate
from lockcast.pgconn import connect, server_version_num, with_dbname
from lockcast.profile import dump_schema
from lockcast.schema_check import _stable, matches

SQL = "ALTER TABLE accounts ADD COLUMN tags text[]"
SENSITIVE = "service=private-profile-service"
CREATED = "2026-12-20T15:33:09+00:00"
DSN = os.getenv("LOCKCAST_TEST_DSN")


def frame(key, body):
    return (f"--\n-- PostgreSQL database dump\n--\n\n\\restrict {key}\n{body}\n"
            f"--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict {key}\n\n")


def test_only_outer_random_guard_changes_are_irrelevant():
    body = "CREATE FUNCTION f() RETURNS text AS $$ SELECT 'a'\n\\restrict inside\n$$ LANGUAGE SQL;"
    a, b = frame("x1", body), frame("z2", body)
    assert _stable(a) == _stable(b)
    assert _stable(a) != _stable(b.replace("inside", "changed"))
    assert _stable(body) == body
    for invalid in ["   ", b[:-5], b.replace("z2", "x3", 1)]:
        with pytest.raises(ValueError):
            _stable(invalid)


@pytest.fixture
def measured(toy_profile, monkeypatch):
    toy_profile["created_at"] = CREATED
    calls = []

    def check(self, files):
        calls.append(files)
        f = SimpleNamespace(statements=[SimpleNamespace(error=None, sqlstate=None)], findings=[], risks=[],
                            integrity=[], alternative=None, fix=None, tx_mode="file", lock_verdict="safe",
                            verdict="safe", worst_seconds=0.01, episodes=[])
        return SimpleNamespace(files=[f], twin={"steps": [1]}, warnings=[], verdict="safe")

    monkeypatch.setattr(Engine, "check", check)
    return toy_profile, calls


def test_offline_positive_identifies_the_snapshot(measured):
    profile, calls = measured
    result = Gate(profile, "scratch")(SQL)
    assert len(calls) == 1 and result["decision"] == "allow"
    assert result["profile_created_at"] == CREATED
    check = result["schema_check"]
    assert check["status"] == "not-configured" and not check["verified"]
    assert CREATED in result["next_step"] and "not verified" in result["next_step"]


@pytest.mark.parametrize("dsn,required", [(None, True), ("", False), ("  ", True), (SENSITIVE, False)])
def test_unavailable_blocks_without_leaking_credentials(measured, monkeypatch, dsn, required):
    profile, calls = measured

    def offline(*args):
        raise RuntimeError(SENSITIVE)

    monkeypatch.setattr(schema_check, "matches", offline)
    result = Gate(profile, "scratch", schema_dsn=dsn, require_schema_check=required)(SQL)
    assert not calls and result["decision"] == "block" and result["verdict"] == "unverified"
    assert result["schema_check"]["required"] and result["reason_code"] == "schema-unavailable"
    assert CREATED in result["next_step"] and SENSITIVE not in json.dumps(result)


@pytest.mark.parametrize("status", ["changed", "unavailable"])
def test_session_does_not_cache_or_grant_after_a_race(measured, monkeypatch, status):
    profile, calls = measured
    answers = iter([True, True, True, status, False])

    def live(p, dsn, exe):
        assert (p, dsn, exe) == (profile, SENSITIVE, "operator-pg-dump")
        value = next(answers)
        if value == "unavailable":
            raise OSError(SENSITIVE)
        return value is True

    monkeypatch.setattr(schema_check, "matches", live)
    gate = Gate(profile, "scratch", schema_dsn=SENSITIVE, pg_dump="operator-pg-dump")
    approved = gate(SQL)
    assert approved["decision"] == "allow" and approved["schema_check"]["verified"]
    assert approved["schema_check"]["checked_at"]
    changed = gate(SQL)
    assert changed["decision"] == "block" and changed["schema_check"]["status"] == status
    assert changed["rehearsal"] == "measured" and SENSITIVE not in json.dumps(changed)
    early = gate(SQL)
    assert early["decision"] == "block" and early["reason_code"] == "schema-changed"
    assert early["rehearsal"] == "not-run" and len(calls) == 2


def test_no_executable_advice_after_drift(measured, monkeypatch):
    profile, _ = measured
    monkeypatch.setattr(schema_check, "matches", lambda *args: False)
    gate = Gate(profile, "scratch", schema_dsn=SENSITIVE)
    monkeypatch.setattr(gate, "_review", lambda *_: dict(decision="block", verdict="dangerous",
                                                        alternative={"sql": "example"}))
    result = gate(SQL)
    assert result["alternative"] is None and result["verdict"] == "dangerous"
    assert result["reason_code"] == "schema-changed"


def test_invalid_input_stops_before_source_connection(measured, monkeypatch):
    profile, calls = measured
    monkeypatch.setattr(schema_check, "matches", lambda *args: pytest.fail("unexpected live connection"))
    result = Gate(profile, "scratch", schema_dsn=SENSITIVE)("SELEC 1; DROP TABLE accounts;")
    assert not calls and result["verdict"] == "fails" and result["decision"] == "block"
    assert result["schema_check"]["status"] == "skipped" and CREATED in result["next_step"]


def test_snapshot_command_no_password_on_command_line(monkeypatch):
    monkeypatch.setenv("LOCKCAST_SCHEMA_DSN", SENSITIVE)

    def run(cmd, **kwargs):
        assert "--no-password" in cmd and "--snapshot=example" in cmd
        assert "LOCKCAST_SCHEMA_DSN" not in kwargs["env"]
        assert kwargs["env"]["PGPASSWORD"] == "private" and "private" not in str(cmd)
        assert "--schema-only" in cmd and "--section=post-data" in cmd
        return SimpleNamespace(returncode=0, stdout="ddl")

    monkeypatch.setattr("lockcast.profile.subprocess.run", run)
    assert dump_schema("dbname=test password=private", "post-data", snapshot="example") == "ddl"


@pytest.mark.skipif(not DSN, reason="needs a disposable PostgreSQL instance")
def test_live_detects_hidden_trigger_and_function_body_but_ignores_rows():
    name = "lc_drift_" + uuid4().hex[:16]
    dsn = with_dbname(DSN, name)
    with connect(DSN) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        try:
            with connect(dsn) as conn:
                conn.execute("""
                  CREATE SCHEMA hidden;
                  CREATE TABLE hidden.logs(msg text);
                  CREATE FUNCTION hidden.f() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN RETURN NEW; END; $$;
                """)
                profile = dict(database=name, server_version_num=server_version_num(conn),
                               schema=dict(pre_data=dump_schema(dsn, "pre-data"), post_data=dump_schema(dsn, "post-data")))
                conn.execute("INSERT INTO hidden.logs VALUES ('sample')")
                assert matches(profile, dsn, "pg_dump")
                assert not matches(dict(profile, database="other"), dsn, "pg_dump")
                conn.execute("CREATE TRIGGER t AFTER INSERT ON hidden.logs FOR EACH ROW EXECUTE FUNCTION hidden.f()")
                assert not matches(profile, dsn, "pg_dump")
                profile["schema"]["post_data"] = dump_schema(dsn, "post-data")
                assert matches(profile, dsn, "pg_dump")
                conn.execute("""CREATE OR REPLACE FUNCTION hidden.f() RETURNS trigger LANGUAGE plpgsql
                                AS $$ BEGIN RETURN NULL; END; $$;""")
                assert not matches(profile, dsn, "pg_dump")
        finally:
            admin.execute(f"DROP DATABASE {name}")


def test_inline_tls_passphrase_never_forwarded(monkeypatch):
    monkeypatch.setattr("lockcast.profile.subprocess.run", lambda *a, **kw: pytest.fail("unexpected process"))
    with pytest.raises(ValueError, match="service file") as error:
        dump_schema("dbname=test sslpassword=private", "pre-data", snapshot="example")
    assert "private" not in str(error.value)
