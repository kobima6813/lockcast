"""Regression tests for bugs found by the systematic bug hunt."""
import json
from pathlib import Path

import pytest

from lockcast import notwin
from lockcast.engine import make_units
from lockcast.sqlsplit import declared_tx_mode, split_statements

PROF = json.loads((Path(__file__).parent / "data" / "action_sim.profile.json").read_text())


def verdict(sql, name="m.sql"):
    return notwin.check(PROF, [(name, sql)])


def test_unterminated_text_is_a_failing_file_not_a_crash():
    for sql in ("SELECT 'abc", "DO $$ BEGIN", "/* abc"):
        st = split_statements(sql)
        assert len(st) == 1 and st[0].parse_error
        r = verdict(sql)
        assert r.verdict == "fails" and r.files[0].error


def test_one_bad_file_does_not_stop_the_others():
    r = notwin.check(PROF, [("a.sql", "SELECT 'abc"), ("b.sql", "CREATE INDEX i ON orders (created_at);")])
    assert [f.verdict for f in r.files] == ["fails", "dangerous"]
    assert make_units([("a.sql", "SELECT 'abc")], "auto")[0].statements[0].parse_error


def test_byte_order_mark_is_ignored():
    assert verdict("\ufeffCREATE INDEX i ON orders (created_at);").verdict == "dangerous"


def test_unquoted_names_are_case_folded_like_postgres():
    assert verdict("CREATE INDEX i ON ORDERS (Created_At);").verdict == "dangerous"


def test_table_missing_from_profile_is_reported_not_silently_safe():
    r = verdict("CREATE INDEX i ON billing.orders (created_at);")
    assert any("billing.orders is not in the profile" in w for w in r.warnings)
    r = verdict('CREATE INDEX i ON "Orders" (created_at);')
    assert any("not in the profile" in w for w in r.warnings)


def test_drop_table_and_multi_table_truncate_use_every_table():
    assert verdict("DROP TABLE orders;").verdict == "dangerous"
    assert verdict("TRUNCATE orders, billing.nothing;").verdict == "dangerous"


def test_create_index_concurrently_inside_a_transaction_fails():
    r = verdict("BEGIN; CREATE INDEX CONCURRENTLY i ON orders (created_at); COMMIT;")
    assert r.verdict == "fails" and "transaction block" in r.files[0].error
    # outside a transaction it is fine
    assert verdict("CREATE INDEX CONCURRENTLY i ON orders (created_at);").verdict == "safe"
    # ...also when the caller forces whole-file transactions
    r = notwin.check(PROF, [("m.sql", "CREATE INDEX CONCURRENTLY i ON orders (created_at);")], tx_mode="file")
    assert r.verdict == "fails"


def test_markers_inside_string_literals_are_not_markers():
    sql = "SELECT '-- lockcast: no-transaction'; ALTER TABLE orders ADD COLUMN x int;"
    assert declared_tx_mode(sql) is None
    assert declared_tx_mode("-- lockcast: no-transaction\nSELECT 1;") == "none"
    assert declared_tx_mode("  -- +goose NO TRANSACTION\nSELECT 1;") == "none"


def test_non_utf8_file_is_read_not_crashed(tmp_path):
    from lockcast.extract import extract_sql
    p = tmp_path / "a.sql"
    p.write_bytes(b"\xef\xbb\xbf-- caf\xe9\nSELECT 1;")
    sql, _ = extract_sql(str(p))
    assert "SELECT 1" in sql and not sql.startswith("\ufeff")


def test_directory_scan_skips_python_helper_files(tmp_path):
    from lockcast.extract import collect_migration_files
    (tmp_path / "helper.py").write_text("def helper():\n    return 1\n")
    (tmp_path / "001.sql").write_text("SELECT 1;")
    got = [Path(p).name for p, _, _ in collect_migration_files([str(tmp_path)])]
    assert got == ["001.sql"]


def test_license_file_that_is_not_text_is_ignored(tmp_path, monkeypatch):
    from lockcast import licensing
    f = tmp_path / "lic"
    f.write_bytes(b"\xff\xfe\x00\x01")
    monkeypatch.delenv("LOCKCAST_LICENSE", raising=False)
    monkeypatch.setenv("LOCKCAST_LICENSE_FILE", str(f))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "none"))
    assert licensing.find_key(None)[0] is None


def test_damaged_calibration_file_is_ignored(tmp_path, monkeypatch):
    from lockcast import calib
    f = tmp_path / "calib.json"
    f.write_text("{not json")
    monkeypatch.setenv("LOCKCAST_CALIB_FILE", str(f))
    monkeypatch.delenv("LOCKCAST_CALIB", raising=False)
    monkeypatch.setattr(calib, "_cache", None)
    assert calib.params() is None or calib.params() == {}


def test_nul_byte_is_a_failing_file_not_silently_cut():
    st = split_statements("select 1;\x00select 2;")
    assert len(st) == 1 and "NUL" in st[0].parse_error
    assert verdict("\x00\x00").verdict == "fails"


def test_missing_or_broken_config_exits_3_not_1(tmp_path, capsys):
    from lockcast import cli
    bad = tmp_path / "c.toml"
    bad.write_text("this = = broken")
    ok = tmp_path / "ok.sql"
    ok.write_text("select 1;")
    for cfg in (str(tmp_path / "missing.toml"), str(bad)):
        with pytest.raises(SystemExit) as e:
            cli.load_config(cfg)
        assert e.value.code == 3
    err = capsys.readouterr().err
    assert "config file not found" in err and "cannot read config file" in err


def test_ctrl_c_exit_code_and_message(monkeypatch, capsys):
    from lockcast import cli
    monkeypatch.setattr(cli, "cmd_modes", lambda a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert cli.main(["modes"]) == 130
    assert "interrupted" in capsys.readouterr().err


def test_partitioned_parent_is_not_loaded_on_top_of_its_leaves():
    """the twin held twice the rows of a partitioned table: the parent was requested as well as its leaves"""
    from lockcast.twin import complete_fk_rows

    def t(name, kind, **kw):
        return {"schema": "public", "name": name, "kind": kind, "rows": 100000.0, "constraints": [], "partition_of": None,
                "is_partition": False, **kw}
    prof = {"tables": {"public.ev": t("ev", "p"),
                       "public.ev_2025": t("ev_2025", "r", partition_of="public.ev", is_partition=True)}}
    assert complete_fk_rows(prof, {"public.ev_2025": 50000}) == {"public.ev_2025": 50000}


def test_sigterm_unwinds_like_ctrl_c_so_cleanup_runs(monkeypatch):
    import os
    import signal

    from lockcast import cli
    seen = {}

    def slow(a):
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            seen["after_kill"] = True           # not reached: the handler raises
        finally:
            seen["cleanup_ran"] = True
    monkeypatch.setattr(cli, "cmd_modes", slow)
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as e:
        cli.main(["modes"])
    assert e.value.code == 128 + signal.SIGTERM and seen == {"cleanup_ran": True}
    assert signal.getsignal(signal.SIGTERM) == before            # handler is put back


def test_speed_note_when_probe_and_profile_disagree():
    from lockcast.policy import speed_note
    assert speed_note(1.0, 1.1) is None
    assert speed_note(1.97, 1.0) is not None and "1.97" in speed_note(1.97, 1.0)
    n = speed_note(1.0, 2.0)
    assert n and "2.0x longer" in n
    assert speed_note(0, 1.0) is None and speed_note(1.0, 0) is None


def test_profile_save_is_atomic_and_leaves_no_temp_files(tmp_path, monkeypatch):
    from lockcast import profile as P
    target = tmp_path / "p.json"
    target.write_text('{"keep": "me"}')

    def boom(*a, **k):
        a[1].write("{half")
        raise OSError("disk full")
    monkeypatch.setattr(P.json, "dump", boom)
    with pytest.raises(OSError):
        P.save({"a": 1}, str(target))
    assert target.read_text() == '{"keep": "me"}'                  # the good file is untouched
    assert [p.name for p in tmp_path.iterdir()] == ["p.json"]       # and no temp file is left behind
    monkeypatch.undo()
    P.save({"a": 1}, str(target))
    assert json.loads(target.read_text()) == {"a": 1}


def test_profile_to_unwritable_place_fails_before_reading_production(tmp_path, capsys):
    from lockcast import cli
    rc = cli.main(["profile", "--dsn", "host=/nonexistent", "-o", str(tmp_path / "nodir" / "p.json")])
    assert rc == 3 and "cannot write the profile" in capsys.readouterr().err
    rc = cli.main(["profile", "--dsn", "host=/nonexistent", "-o", str(tmp_path)])
    assert rc == 3


def test_pg_dump_errors_are_explained(tmp_path):
    from lockcast import profile as P
    with pytest.raises(RuntimeError, match="pg_dump was not found"):
        P.dump_schema("host=/nonexistent", "pre-data", pg_dump=str(tmp_path / "no-such-pg_dump"))
    fake = tmp_path / "pg_dump"
    fake.write_text("#!/bin/sh\necho 'pg_dump: error: query failed: ERROR: permission denied for table t' >&2\n"
                    "echo 'pg_dump: detail: Query was: LOCK TABLE a, b, c IN ACCESS SHARE MODE' >&2\nexit 1\n")
    fake.chmod(0o755)
    with pytest.raises(RuntimeError) as e:
        P.dump_schema("host=/nonexistent", "pre-data", pg_dump=str(fake))
    msg = str(e.value)
    assert "USAGE on every schema" in msg and "LOCK TABLE" not in msg


def test_markdown_report_survives_backticks_in_file_names_and_sql():
    from lockcast.report.markdown import _code, render_markdown
    assert _code("a`b") == "``a`b``"
    assert _code("`x`") == "`` `x` ``"
    assert _code("plain") == "`plain`"
    r = notwin.check(PROF, [("we`ird.sql", "UPDATE orders SET status = '`x`' WHERE id > 0;")])
    md = render_markdown(r)
    assert "### 🔴 ``we`ird.sql``" in md
    assert "``UPDATE orders SET status = '`x`'" in md


# ---- stale-twin reaper (no database) ----
def test_mark_roundtrip_and_owner_liveness():
    import os
    import socket

    from lockcast.twin import make_mark, owner_is_dead, parse_mark
    m = parse_mark(make_mark(keep=False))
    assert m and m["pid"] == os.getpid() and m["keep"] is False
    assert owner_is_dead(m) is False                                  # this very process
    assert parse_mark(make_mark(keep=True))["keep"] is True
    dead = dict(m, pid=2**22 + 12345)                                 # above pid_max on most systems
    assert owner_is_dead(dead) is True
    reused = dict(m, pst="1")                                         # same pid, different start time
    if m["pst"] != "-":
        assert owner_is_dead(reused) is True
    other = dict(m, host="some-other-machine-" + socket.gethostname())
    assert owner_is_dead(other) is None                               # cannot tell: never auto-dropped by pid
    assert parse_mark("hello") is None and parse_mark(None) is None and parse_mark("lockcast-twin:1 pid=x started=y") is None


class _FakeAdmin:
    def __init__(self, rows):
        self.rows, self.dropped = rows, []

    def execute(self, sql, params=None):
        class R:
            def __init__(s, rows):
                s._r = rows

            def fetchall(s):
                return s._r
        if sql.lstrip().upper().startswith("DROP DATABASE"):
            self.dropped.append(sql)
            return R([])
        return R(self.rows)


def test_find_stale_only_touches_lockcast_names_with_a_dead_owner(monkeypatch):
    import os
    import time

    from lockcast import twin
    here = twin.make_mark()
    dead = twin.make_mark(pid=2**22 + 777).replace("started=", "started=")
    remote_old = f"{twin.MARK} host=elsewhere pid=5 pst=- started={int(time.time()) - 3 * 86400} keep=0"
    remote_new = f"{twin.MARK} host=elsewhere pid=5 pst=- started={int(time.time()) - 60} keep=0"
    kept = twin.make_mark(keep=True, pid=2**22 + 778)
    rows = [("lockcast_t_0123456789ab_1f2e3d", dead), ("lockcast_w1f2e3d_2", dead), ("lockcast_t_0123456789ab_1f2e3d4c", here),
            ("lockcast_t_0123456789ab", kept), ("lockcast_t_ffffffffffff_aa", remote_old), ("lockcast_t_eeeeeeeeeeee_bb", remote_new),
            ("lockcast_t_dddddddddddd_cc", None), ("production", dead), ("lockcastX", dead), ("lockcast_users", dead),
            ("other_t_0123456789ab_1", dead)]
    monkeypatch.setattr(twin, "fetchall", lambda conn, sql, params=None: rows)
    got = {s.name for s in twin.find_stale(object(), "lockcast")}
    assert got == {"lockcast_t_0123456789ab_1f2e3d", "lockcast_w1f2e3d_2", "lockcast_t_ffffffffffff_aa"}
    assert os.getpid() == twin.parse_mark(here)["pid"]
    assert {s.name for s in twin.find_stale(object(), "lockcast", include_kept=True)} - got == {"lockcast_t_0123456789ab"}
    assert {s.name for s in twin.find_stale(object(), "lockcast", include_unmarked=True)} - got == {"lockcast_t_dddddddddddd_cc"}
    adm = _FakeAdmin([])
    done = twin.reap(adm, 170000, twin.find_stale(object(), "lockcast"))
    assert all(s.dropped for s in done) and len(adm.dropped) == 3 and all("WITH (FORCE)" in d for d in adm.dropped)


def test_mark_inside_a_finished_twins_json_metadata_is_read():
    import json

    from lockcast.twin import make_mark, parse_mark
    meta = json.dumps({"lockcast_twin": 1, "rows": {}, "owner": make_mark(keep=True)})
    m = parse_mark(meta)
    assert m and m["keep"] is True
    assert parse_mark(json.dumps({"lockcast_twin": 1})) is None and parse_mark("{broken") is None
