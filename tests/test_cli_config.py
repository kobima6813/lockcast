"""CLI config and option parsing: zeros must not become defaults; the reaper must not touch foreign names."""
from __future__ import annotations

import pytest

from lockcast import cli, licensing
from lockcast.engine import Options


def _args(*extra):
    return cli.build_parser().parse_args(["check", "f.sql", "--profile", "p.json", "--twin-dsn", "host=/tmp", *extra])


def test_options_defaults_match_the_engine():
    opt = cli._options(_args(), {})
    assert opt.budget_fraction == Options.budget_fraction == 0.02
    assert opt.repeats == Options.repeats == 3
    assert opt.max_twin_bytes == Options.max_twin_bytes == 2 << 30
    src = __import__("inspect").getsource(cli.build_parser)
    assert "default 0.02" in src and "default 0.05" not in src


def test_zero_or_missing_is_not_silently_replaced_by_the_default():
    # a zero used to be treated as missing because of `value or default`
    with pytest.raises(SystemExit) as e:
        cli._options(_args("--twin-fraction", "0"), {})
    assert e.value.code == 3
    with pytest.raises(SystemExit) as e:
        cli._options(_args("--repeats", "0"), {})
    assert e.value.code == 3
    with pytest.raises(SystemExit) as e:
        cli._options(_args(), {"twin_max_size": "0B"})
    assert e.value.code == 3
    opt = cli._options(_args("--twin-fraction", "0.05", "--repeats", "1", "--twin-max-size", "100MB"),
                       {"twin_fraction": 0.9, "repeats": 9, "twin_max_size": "8GB"})
    assert opt.budget_fraction == 0.05 and opt.repeats == 1 and opt.max_twin_bytes == 100 << 20
    opt = cli._options(_args(), {"twin_fraction": 0.03, "repeats": 4, "twin_max_size": "1GB"})
    assert opt.budget_fraction == 0.03 and opt.repeats == 4 and opt.max_twin_bytes == 1 << 30


def test_flags_override_config_and_bad_config_exits_3(tmp_path, capsys):
    (tmp_path / "tables.toml").write_text("tables = [1, 2]\n")
    with pytest.raises(SystemExit) as e:
        cli.load_config(str(tmp_path / "tables.toml"))
    assert e.value.code == 3
    assert "[tables] must be a table" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        cli._options(_args(), {"twin_fraction": "nope"})
    assert e.value.code == 3


def test_license_key_flag_is_reported_as_key():
    key, src = licensing.find_key("LC1.abc.def")
    assert key == "LC1.abc.def" and src == "--key"


def test_find_stale_never_selects_postgres_or_another_prefix(monkeypatch):
    from lockcast import twin
    dead = twin.make_mark(pid=2**22 + 999)
    rows = [
        ("postgres", dead),
        ("template0", dead),
        ("app_t_0123456789ab", dead),
        ("lockcast", dead),
        ("lockcast_users", dead),
        ("lockcast_t_0123456789ab", dead),
        ("lockcast_wabc_1", dead),
    ]
    monkeypatch.setattr(twin, "fetchall", lambda *a, **k: rows)
    assert {s.name for s in twin.find_stale(object(), "lockcast")} == {"lockcast_t_0123456789ab", "lockcast_wabc_1"}
    assert {s.name for s in twin.find_stale(object(), "postgres")} == set()
    assert {s.name for s in twin.find_stale(object(), "app")} == {"app_t_0123456789ab"}


def test_explain_error_does_not_say_cannot_read_none_and_scrubs_passwords():
    from lockcast.cli import explain_error
    msg = explain_error(FileNotFoundError("something missing"))
    assert "None" not in msg
    missing = FileNotFoundError(2, "No such file", "/tmp/lockcast.profile.json")
    class A:
        profile = "/tmp/lockcast.profile.json"
    msg = explain_error(missing, A())
    assert "lockcast.profile.json" in msg and "lockcast profile" in msg
    assert "s3cret" not in explain_error(ValueError("failed for postgresql://user:s3cret@host/db"))
    assert "s3cret" not in explain_error(ValueError("failed for host=h user=u password=s3cret dbname=db"))


def test_explain_error_create_database_is_not_confused_with_checkpoint():
    from lockcast.cli import explain_error
    class A:
        cmd = "check"
    class E(Exception):
        pass
    E.__module__ = "psycopg.errors"
    E.__name__ = "InsufficientPrivilege"
    msg = explain_error(E("permission denied to execute CHECKPOINT command"), A())
    assert "pg_checkpoint" in msg and "CREATEDB" in msg
    # the old bug: every permission error was explained as "needs CREATEDB" only, as if CHECKPOINT were that
    assert "cannot create a database" not in msg
    msg2 = explain_error(E("permission denied to create database"), A())
    assert "Grant CREATEDB" in msg2 and "pg_checkpoint" not in msg2


def test_explain_error_disk_full_is_plain():
    from lockcast.cli import explain_error
    class A:
        cmd = "check"
    class E(Exception):
        pass
    E.__module__ = "psycopg.errors"
    E.__name__ = "DiskFull"
    msg = explain_error(E("could not write to file \"pg_wal/xlogtemp\": No space left on device"), A())
    assert "out of disk space" in msg and "--twin-max-size" in msg
    assert "s3cret" not in msg


def test_explain_error_connection_loss_is_tool_error():
    import psycopg
    from lockcast.cli import explain_error
    msg = explain_error(psycopg.OperationalError(
        "consuming input failed: server closed the connection unexpectedly"))
    assert "tool error" in msg
    assert "migration that fails" in msg
    assert "lockcast_*" in msg
    scrubbed = explain_error(psycopg.OperationalError(
        "server closed the connection unexpectedly for host=h password=s3cret"))
    assert "s3cret" not in scrubbed
