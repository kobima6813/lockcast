"""Public CLI, policy composition and agent rejection without a server."""
import hashlib
import io
import json

import pytest

from lockcast import cli, notwin
from lockcast.gate import Gate
from lockcast.report import render_markdown, render_text


@pytest.fixture
def small(toy_profile):
    toy_profile["tables"]["public.invoices"]["heap_bytes"] = 8192
    toy_profile["tables"]["public.invoices"]["rows"] = 17
    return toy_profile


@pytest.mark.parametrize("sql", [
    "DROP TABLE invoices", "TRUNCATE invoices", "DELETE FROM invoices", "ALTER TABLE invoices DROP COLUMN ref",
    "DELETE FROM invoices WHERE 1=1", "UPDATE invoices SET status=NULL", "ALTER TABLE invoices ALTER ref TYPE varchar(8)",
    "TRUNCATE invoices CASCADE", "DROP TABLE invoices CASCADE",
])
def test_small_table_can_be_fast_and_destructive(sql, small):
    report = notwin.check(small, [("migration.sql", sql)])
    fr, = report.files
    assert fr.lock_verdict == "safe"
    assert report.verdict == fr.verdict == "dangerous"
    assert fr.fix is None
    assert fr.alternative["equivalent"] is False and fr.alternative["status"] == "not-run"
    assert fr.risks[0].category == "data-loss"
    for render in (render_markdown, render_text):
        body = render(report)
        assert "Data loss risk" in body and "not equivalent, not-run" in body
        assert "Safe rewrite" not in body and fr.risks[0].code in body


def test_failures_dominate_and_diagnostics_survive(small):
    files = [("mixed.sql", "SELEC 1;\nDROP TABLE invoices;"),
             ("fn.sql", "CREATE FUNCTION f() RETURNS void LANGUAGE SQL AS $$DELETE FROM invoices$$;"),
             ("opaque.sql", "DO $$ BEGIN EXECUTE format('SELECT %s', 1); END $$;"),
             ("ok.sql", "ALTER TABLE invoices ADD COLUMN note text;")]
    report = notwin.check(small, files)
    assert report.verdict == "fails"
    assert [f.verdict for f in report.files] == ["fails", "dangerous", "unverified", "safe"]
    assert report.files[0].risks[0].line == 2
    assert all(f.alternative is None for f in report.files)
    assert not report.files[-1].risks
    assert notwin.check(small, files[2:]).verdict == "unverified"


def test_runner_regex_cannot_discard_plain_sql(tmp_path, capsys, small):
    f = tmp_path / "input.sql"
    f.write_text("-- op.execute('SELECT 1')\nTRUNCATE invoices;")
    p = tmp_path / "p.json"
    p.write_text(json.dumps(small))
    args = ["check", str(f), "--no-twin", "--profile", str(p), "--format", "json"]
    for flags, rc in [([], 1), (["--fail-on", "never"], 0)]:
        assert cli.main(args + flags) == rc
        doc = json.loads(capsys.readouterr().out)
        assert doc["verdict"] == "dangerous"
        assert doc["files"][0]["risks"][0]["estimated_rows"] == 17
    f.write_text("SELEC 1; DROP TABLE invoices;")
    assert cli.main(args) == 2


@pytest.mark.parametrize("sql", [
    "", "/* empty */", "SELEC 1;", "DROP TABL invoices;", "SELECT 'bad", "SELECT 1; \x00",
    "DO $$ BEGIN DELETE FROM invoices; END $$", "CALL f()", "SELECT danger()",
    "SELECT * FROM invoices", "SET search_path=public", "DROP DATABASE other", "COPY invoices TO STDOUT",
    "CREATE EXTENSION foo", "DELETE FROM pg_catalog.pg_class", "TRUNCATE absent", "DELETE FROM invoices RETURNING *",
    "CREATE INDEX x ON invoices ((lower(ref)))", "ALTER TABLE invoices ADD c int DEFAULT danger()",
    "SELECT 1;" * 33, " " * (128 * 1024 + 1),
])
def test_rejection_before_any_execution(sql, small, monkeypatch):
    def must_not_run(*args, **kwargs):
        pytest.fail("inadmissible request reached a twin")
    monkeypatch.setattr("lockcast.gate.Engine", must_not_run)
    decision = Gate(small, "isolated")(sql)
    assert decision["decision"] == "block" and decision["rehearsal"] == "not-run"
    assert decision["verdict"] in ("fails", "unverified", "dangerous")


def test_agent_callbacks_fail_closed_and_ignore_runner_markers(small, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("credential detail")
    monkeypatch.setattr("lockcast.gate.Engine", unavailable)
    gate = Gate(small, "operator-secret")
    sql = "-- +goose Up\nSELECT 1;\n-- +goose Down\nSELEC 1; DELETE FROM invoices;"
    result = gate(sql)
    assert result["verdict"] == "fails" and result["risks"][0]["code"] == "delete-all"
    assert result["sql_sha256"] == hashlib.sha256(sql.encode()).hexdigest()
    error = gate("ALTER TABLE invoices ADD COLUMN note text;")
    assert error["verdict"] == "error" and error["decision"] == "block"
    assert "credential" not in str(error) and "operator-secret" not in str(error)


def test_agent_cli_requires_twin_and_never_uses_repository_config(tmp_path, monkeypatch, capsys, small):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LOCKCAST_TWIN_DSN", raising=False)
    (tmp_path / "p.json").write_text(json.dumps(small))
    (tmp_path / ".lockcast.toml").write_text('twin_dsn = "ignored"\nno_twin = true')
    monkeypatch.setattr("sys.stdin", io.StringIO("SELEC 1"))
    args = ["gate", "--profile", "p.json"]
    assert cli.main(args) == 3
    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    assert cli.main(args + ["--twin-dsn", "dummy"]) == 2
    assert json.loads(capsys.readouterr().out)["verdict"] == "fails"


def test_gate_allows_only_measured_decisions(tmp_path, small, monkeypatch, capsys):
    from types import SimpleNamespace

    def incomplete(*args, **kwargs):
        def check(files):
            fr = notwin.check(small, files).files[0]
            return SimpleNamespace(verdict="safe", files=[fr], twin={"steps": []}, warnings=[])
        return SimpleNamespace(check=check)
    monkeypatch.setattr("lockcast.gate.Engine", incomplete)
    p = tmp_path / "p.json"
    p.write_text(json.dumps(small))
    sql = b"SELECT 1;\r\n"
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(sql)))
    assert cli.main(["gate", "--profile", str(p), "--twin-dsn", "dummy"]) == 1
    decision = json.loads(capsys.readouterr().out)
    assert decision["decision"] == "block" and decision["verdict"] == "unverified"
    assert decision["sql_sha256"] == hashlib.sha256(sql).hexdigest()


def test_no_twin_missing_blocking_target_and_literal_decoy(small):
    report = notwin.check(small, [("missing.sql", "CREATE INDEX x ON archive.orders (id)")])
    assert report.verdict == "unverified"
    sql = "SELECT 'CREATE TABLE invoices'; CREATE INDEX x ON invoices (id)"
    assert notwin.check(small, [("m.sql", sql)]).files[0].episodes


def test_profile_never_samples_json_rows(monkeypatch):
    from lockcast import profile, hostbench

    class Fake:
        def execute(self, *args):
            pass

        def close(self):
            pass

    queries = []

    def scalar(conn, query):
        queries.append(query)
        return 160000 if query == "SHOW server_version_num" else 1

    def fetch(conn, query, *args):
        queries.append(query)
        if query == profile._REL_SQL:
            return [(42, "public", "events", "r", 10, 1, 8192, 0, 0, False, "p", None, 10, None)]
        if query == profile._COL_SQL:
            return [(42, 1, "payload", "jsonb", "jsonb", "b", "U", -1, False, None, "", "", None, None,
                     0, 24, -1, None, None, None, None, "pg_catalog.jsonb")]
        return []

    monkeypatch.setattr(profile, "connect", lambda *args, **kwargs: Fake())
    monkeypatch.setattr(profile, "scalar", scalar)
    monkeypatch.setattr(profile, "fetchall", fetch)
    monkeypatch.setattr(hostbench, "run_probes_robust", lambda *args, **kwargs: {})
    prof = profile.collect("mock", schema_pre="", schema_post="")
    assert "json_shapes" not in prof["tables"]["public.events"]["columns"][0]["stats"]
    assert all("TABLESAMPLE" not in query.upper() and "public.events" not in query for query in queries)


@pytest.mark.parametrize("sql", ["DROP DATABASE shop", "ALTER DATABASE shop RENAME TO lost",
                                 "ALTER SYSTEM RESET ALL", "COPY invoices TO STDOUT", "DROP ROLE cashier"])
def test_direct_cluster_operations_never_reach_working_clone(sql, small):
    from lockcast.engine import Engine, Options
    # No reachable server. The batch must be declined before the first clone.
    report = Engine(small, "host=invalid", Options(speed_factor=1)).check([
        ("before.sql", "SELECT 1"), ("outside.sql", sql)])
    assert report.verdict == report.verdict_strict in ("dangerous", "unverified")
    assert report.files[0].verdict == "unverified" and not report.twin["steps"]
    assert any(r.code == "outside-clone" for r in report.files[1].risks)
