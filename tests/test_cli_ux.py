"""Error messages, exit codes and the no-twin syntax check. No database needed."""
import json
import socket

import pytest

from lockcast import cli
from lockcast.cli import EXIT_ERROR, EXIT_FAILS, EXIT_SAFE, explain_error

PROFILE = {"lockcast_profile": 1, "tables": {"public.orders": {"heap_bytes": 234_061_824, "toast_bytes": 8192, "rows": 4_000_000}},
           "database_bytes": 10**9, "settings": {}}


@pytest.fixture
def prof(tmp_path):
    p = tmp_path / "p.json"
    p.write_text(json.dumps(PROFILE))
    return str(p)


def test_usage_error_exits_3_not_2(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["check", "x.sql", "--budget", "abc"])
    assert e.value.code == EXIT_ERROR
    with pytest.raises(SystemExit) as e:
        cli.main(["nonsense"])
    assert e.value.code == EXIT_ERROR
    assert "not a duration" not in capsys.readouterr().out


def test_help_lists_exit_codes(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "exit codes" in out and "the migration would fail" in out and "--no-twin" in out


def test_missing_profile_and_file(tmp_path, prof, capsys, monkeypatch):
    monkeypatch.delenv("LOCKCAST_PROFILE", raising=False)
    f = tmp_path / "m.sql"; f.write_text("select 1;")
    assert cli.main(["check", str(f), "--profile", str(tmp_path / "nope.json"), "--no-twin"]) == EXIT_ERROR
    assert "no such file" in capsys.readouterr().err
    assert cli.main(["check", str(tmp_path / "gone.sql"), "--profile", prof, "--no-twin"]) == EXIT_ERROR
    assert "gone.sql" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        cli.main(["check", str(f)])
    assert e.value.code == EXIT_ERROR
    assert "--profile" in capsys.readouterr().err


def test_bad_profile_contents(tmp_path, capsys):
    f = tmp_path / "m.sql"; f.write_text("select 1;")
    for body in ("{bad", "[]", '{"a": 1}'):
        p = tmp_path / "p.json"; p.write_text(body)
        assert cli.main(["check", str(f), "--profile", str(p), "--no-twin"]) == EXIT_ERROR
        err = capsys.readouterr().err
        assert "error:" in err and "Traceback" not in err


def test_no_twin_syntax_error_is_fails_not_safe(tmp_path, prof, capsys):
    f = tmp_path / "m.sql"; f.write_text("ALTER TABL orders ADD COLUMN x int;")
    assert cli.main(["check", str(f), "--profile", prof, "--no-twin"]) == EXIT_FAILS
    assert "syntax error" in capsys.readouterr().out


def test_no_twin_ok_file_is_safe(tmp_path, prof):
    f = tmp_path / "m.sql"; f.write_text("ALTER TABLE orders ADD COLUMN x int;")
    assert cli.main(["check", str(f), "--profile", prof, "--no-twin"]) == EXIT_SAFE


def test_bad_dsn_messages_do_not_echo_the_password(capsys):
    assert cli.main(["profile", "--dsn", "not a dsn with SECRETPW"]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "valid connection string" in err and "SECRETPW" not in err


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_refused_connection_message(capsys, tmp_path):
    dsn = f"postgresql://u:SECRETPW@127.0.0.1:{_free_port()}/db"
    assert cli.main(["profile", "--dsn", dsn, "-o", str(tmp_path / "never.json")]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "cannot connect" in err and "SECRETPW" not in err


def test_explain_error_variants():
    import psycopg
    assert "pg_dump was not found" in explain_error(FileNotFoundError(2, "No such file", "pg_dump"))
    assert "permission denied" in explain_error(PermissionError(13, "denied", "/x/y"))
    e = psycopg.errors.InsufficientPrivilege("permission denied to create database")
    class A: cmd = "check"
    assert "CREATEDB" in explain_error(e, A())
    class B: cmd = "profile"
    assert "pg_monitor" in explain_error(psycopg.errors.InsufficientPrivilege("permission denied for table x"), B())
    assert "statement timeout" in explain_error(psycopg.errors.QueryCanceled("canceling statement due to statement timeout"), A())
    assert "password" in explain_error(psycopg.OperationalError('FATAL:  password authentication failed for user "u"'))


def test_observer_thread_can_be_stopped_on_every_python():
    """Observer used to assign self._stop, which shadows threading.Thread._stop: join() raised
    "'Event' object is not callable" on Python 3.12 and older. No database is needed: the connection fails fast."""
    from lockcast.runner import Observer
    o = Observer("host=/nonexistent-lockcast-dir port=1 connect_timeout=1", 1)
    o.start()
    o.stop()
    assert not o.is_alive()


def test_twin_ignores_a_set_from_a_newer_pg_dump():
    """A profile taken with pg_dump 17 holds SET transaction_timeout; a PostgreSQL 13 to 16 twin must not fail on it."""
    import psycopg
    from lockcast.twin import TwinBuilder

    class Conn:
        def __init__(self):
            self.ran = []

        def execute(self, sql):
            if sql.startswith("SET transaction_timeout"):
                raise psycopg.errors.UndefinedObject('unrecognized configuration parameter "transaction_timeout"')
            self.ran.append(sql)

    warnings: list[str] = []
    conn = Conn()
    TwinBuilder._apply_ddl(None, conn, "SET transaction_timeout = 0;\nCREATE TABLE t (id int);", "pre-data", warnings, True)
    assert conn.ran == ["CREATE TABLE t (id int)"] or len(conn.ran) == 1
    assert any("transaction_timeout" in w for w in warnings)
    # any other undefined object is still fatal
    class Bad(Conn):
        def execute(self, sql):
            raise psycopg.errors.UndefinedObject("type foo does not exist")
    with pytest.raises(RuntimeError):
        TwinBuilder._apply_ddl(None, Bad(), "CREATE TABLE t (a foo);", "pre-data", [], True)
