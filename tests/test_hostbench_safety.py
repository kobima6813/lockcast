"""Production safety of host-speed probes (v0.11.5).

(a) temp-table probes never issue unqualified DROP TABLE and stay in pg_temp
(b) lockcast profile works on a strictly read-only connection and issues no DDL/DML
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from lockcast.policy import speed_factor

DSN = os.environ.get("LOCKCAST_TEST_DSN")
HOSTBENCH = Path(__file__).resolve().parents[1] / "src" / "lockcast" / "hostbench.py"

# Unqualified bench-table writes: the 0.11.4 hazard.
_UNQUALIFIED = re.compile(
    r"(?i)(?:DROP\s+TABLE(?:\s+IF\s+EXISTS)?|VACUUM|UPDATE|FROM)\s+lockcast_bench_"
)
_DROP_LINE = re.compile(r"(?i)DROP\s+TABLE")


def test_hostbench_source_never_drops_unqualified_bench_tables():
    src = HOSTBENCH.read_text(encoding="utf-8")
    assert "DROP TABLE IF EXISTS lockcast_bench_seq" not in src
    assert "DROP TABLE IF EXISTS lockcast_bench_upd" not in src
    assert _UNQUALIFIED.search(src) is None, _UNQUALIFIED.search(src)
    for i, line in enumerate(src.splitlines(), 1):
        if _DROP_LINE.search(line) and not line.strip().startswith("#") and "``" not in line:
            assert "pg_temp." in line, f"{HOSTBENCH.name}:{i}: {line}"
    assert "pg_temp.{_SEQ}" in src
    assert "pg_temp.{_UPD}" in src
    assert "VACUUM pg_temp.{_SEQ}" in src
    assert "UPDATE pg_temp.{_UPD}" in src
    assert '_SEQ = "lockcast_bench_seq"' in src
    assert '_UPD = "lockcast_bench_upd"' in src


def test_speed_factor_cpu_only_profile_against_full_twin_bench():
    """Default profile stores CPU only; twin still measures seq/upd. Overlap is enough."""
    prod = {"ok": True, "probes": "cpu", "cpu": {"seconds": 2.0}}
    twin = {"ok": True, "probes": "full", "cpu": {"seconds": 1.0},
            "seq": {"seconds": 0.5}, "upd": {"seconds": 0.4}}
    assert abs(speed_factor(prod, twin) - 2.0) < 1e-9
    assert speed_factor(prod, None) == 1.0


def test_profile_help_says_read_only_cpu_and_opt_in_flag(capsys):
    from lockcast import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["profile", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "read-only" in out
    assert "--temp-table-probes" in out
    assert "pg_temp" in out


class _Recorder:
    """Wrap a real connection and record every SQL string executed."""

    def __init__(self, conn, log: list[str]):
        self._conn = conn
        self._log = log

    def execute(self, sql, params=None):
        self._log.append(sql if isinstance(sql, str) else str(sql))
        if params is None:
            return self._conn.execute(sql)
        return self._conn.execute(sql, params)

    def transaction(self):
        return self._conn.transaction()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _write_sql(statements: list[str]) -> list[str]:
    bad = []
    for s in statements:
        u = " ".join(s.split()).upper()
        if u.startswith("SET ") or u.startswith("SHOW ") or u.startswith("SELECT ") or u.startswith("WITH "):
            continue
        if "SET TRANSACTION READ ONLY" in u:
            continue
        # catalog / statistics reads used by profile
        if u.startswith("SELECT") or " FROM PG_" in u or u.startswith("SELECT"):
            continue
        if any(tok in u for tok in ("DROP ", "CREATE ", "VACUUM", "UPDATE ", "INSERT ", "DELETE ",
                                    "ALTER ", "TRUNCATE", "REINDEX", "CLUSTER ")):
            bad.append(s)
    return bad


@pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")
def test_full_probes_do_not_drop_permanent_tables_of_the_same_name():
    from lockcast.hostbench import run_probes
    from lockcast.pgconn import connect, with_dbname

    admin = connect(DSN, autocommit=True)
    db = "lockcast_hb_perm"
    admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {db} TEMPLATE template0")
    dsn = with_dbname(DSN, db)
    conn = connect(dsn, autocommit=True)
    try:
        conn.execute("CREATE TABLE lockcast_bench_seq (id int PRIMARY KEY, note text)")
        conn.execute("INSERT INTO lockcast_bench_seq VALUES (1, 'keep-seq')")
        conn.execute("CREATE TABLE lockcast_bench_upd (id int PRIMARY KEY, v int)")
        conn.execute("INSERT INTO lockcast_bench_upd VALUES (1, 7)")
        conn.close()

        out = run_probes(dsn, repeats=1, use_cache=False)
        assert out.get("ok"), out

        conn = connect(dsn, autocommit=True)
        seq = conn.execute("SELECT id, note FROM lockcast_bench_seq").fetchall()
        upd = conn.execute("SELECT id, v FROM lockcast_bench_upd").fetchall()
        assert seq == [(1, "keep-seq")]
        assert upd == [(1, 7)]
        # permanent tables were not rewritten into the bench shape
        cols = [r[0] for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'lockcast_bench_seq'::regclass "
            "AND attnum > 0 AND NOT attisdropped ORDER BY attnum")]
        assert cols == ["id", "note"]
    finally:
        try:
            conn.close()
        except Exception:
            pass
        admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        admin.close()


@pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")
def test_full_probes_sql_qualifies_pg_temp(monkeypatch):
    from lockcast import hostbench
    from lockcast.pgconn import connect as real_connect, with_dbname

    admin = real_connect(DSN, autocommit=True)
    db = "lockcast_hb_sql"
    admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {db} TEMPLATE template0")
    dsn = with_dbname(DSN, db)
    log: list[str] = []

    def wrapped(dsn_, **kw):
        return _Recorder(real_connect(dsn_, **kw), log)

    monkeypatch.setattr(hostbench, "connect", wrapped)
    try:
        out = hostbench.run_probes(dsn, repeats=1, use_cache=False)
        assert out.get("ok"), out
        drops = [s for s in log if re.search(r"(?i)DROP\s+TABLE", s)]
        assert drops, log
        for s in drops:
            assert "pg_temp." in s, s
            assert re.search(r"(?i)DROP\s+TABLE\s+IF\s+EXISTS\s+lockcast_bench_", s) is None
        for s in log:
            if re.search(r"(?i)\b(VACUUM|UPDATE)\b", s):
                assert "pg_temp." in s, s
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        admin.close()


@pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")
def test_profile_on_read_only_role_issues_no_writes(tmp_path, monkeypatch):
    from lockcast import hostbench
    from lockcast import profile as P
    from lockcast.pgconn import connect as real_connect, with_dbname
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    admin = real_connect(DSN, autocommit=True)
    db, role = "lockcast_hb_ro", "lockcast_hb_ro_role"
    try:
        admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    except Exception:
        admin.execute(f"DROP DATABASE IF EXISTS {db}")
    try:
        admin.execute(f'DROP ROLE IF EXISTS "{role}"')
    except Exception:
        pass
    admin.execute(f"CREATE DATABASE {db} TEMPLATE template0")
    admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'x' NOSUPERUSER NOCREATEDB")
    admin.execute(f'GRANT CONNECT ON DATABASE {db} TO {role}')
    setup = real_connect(with_dbname(DSN, db), autocommit=True)
    setup.execute("CREATE TABLE orders (id int PRIMARY KEY, created_at timestamptz)")
    setup.execute("INSERT INTO orders SELECT g, now() FROM generate_series(1, 50) g")
    setup.execute("ANALYZE")
    # decoys: a writable profile in 0.11.4 would DROP these
    setup.execute("CREATE TABLE lockcast_bench_seq (id int PRIMARY KEY, note text)")
    setup.execute("INSERT INTO lockcast_bench_seq VALUES (1, 'keep-seq')")
    setup.execute("CREATE TABLE lockcast_bench_upd (id int PRIMARY KEY, v int)")
    setup.execute("INSERT INTO lockcast_bench_upd VALUES (1, 7)")
    setup.execute(f'GRANT USAGE ON SCHEMA public TO {role}')
    setup.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}')
    setup.close()
    admin.execute(f'REVOKE TEMP ON DATABASE {db} FROM {role}')
    admin.execute(f'REVOKE TEMP ON DATABASE {db} FROM PUBLIC')
    admin.execute(f'ALTER ROLE {role} SET default_transaction_read_only = on')

    params = conninfo_to_dict(DSN)
    params.update(dbname=db, user=role, password="x")
    ro_dsn = make_conninfo(**params)

    log: list[str] = []

    def wrapped(dsn_, **kw):
        return _Recorder(real_connect(dsn_, **kw), log)

    monkeypatch.setattr(P, "connect", wrapped)
    monkeypatch.setattr(hostbench, "connect", wrapped)

    try:
        prof = P.collect(ro_dsn, schema_pre="CREATE TABLE orders (id int PRIMARY KEY, created_at timestamptz);",
                         schema_post="")
        bench = prof["host_benchmark"]
        assert bench.get("ok"), bench
        assert bench.get("probes") == "cpu"
        assert bench["cpu"]["seconds"] > 0
        assert "seq" not in bench and "upd" not in bench
        writes = _write_sql(log)
        assert writes == [], writes
        joined = "\n".join(log).upper()
        assert "DROP TABLE" not in joined
        assert "CREATE TEMP" not in joined
        assert "VACUUM" not in joined
        assert "UPDATE " not in joined

        check = real_connect(with_dbname(DSN, db), autocommit=True)
        assert check.execute("SELECT note FROM lockcast_bench_seq WHERE id = 1").fetchone()[0] == "keep-seq"
        assert check.execute("SELECT v FROM lockcast_bench_upd WHERE id = 1").fetchone()[0] == 7
        check.close()

        # CLI path as well
        out = tmp_path / "p.json"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONPATH"] = os.path.join(os.path.dirname(__file__), "..", "src")
        r = subprocess.run(
            [sys.executable, "-m", "lockcast", "profile", "--dsn", ro_dsn, "-o", str(out), "-q"],
            capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        saved = json.loads(out.read_text())
        assert saved["host_benchmark"]["ok"] is True
        assert saved["host_benchmark"].get("probes") == "cpu"
        assert "seq" not in saved["host_benchmark"]
    finally:
        try:
            admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        except Exception:
            admin.execute(f"DROP DATABASE IF EXISTS {db}")
        try:
            admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        except Exception:
            pass
        admin.close()


@pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")
def test_cpu_probes_succeed_when_session_is_read_only():
    from lockcast.hostbench import run_cpu_probes, run_probes_robust
    from lockcast.pgconn import connect, with_dbname

    admin = connect(DSN, autocommit=True)
    db = "lockcast_hb_ro_cpu"
    admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {db} TEMPLATE template0")
    dsn = with_dbname(DSN, db)
    conn = connect(dsn, autocommit=True)
    conn.execute("ALTER DATABASE lockcast_hb_ro_cpu SET default_transaction_read_only = on")
    conn.close()
    try:
        out = run_cpu_probes(dsn, repeats=1, use_cache=False)
        assert out.get("ok"), out
        assert out["cpu"]["seconds"] > 0
        robust = run_probes_robust(dsn, rounds=1, repeats=1, pause_s=0, temp_tables=False)
        assert robust.get("ok"), robust
        # full temp-table probes must fail on a read-only database, not drop anything
        full = run_probes_robust(dsn, rounds=1, repeats=1, pause_s=0, temp_tables=True)
        assert full.get("ok") is False
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        admin.close()
