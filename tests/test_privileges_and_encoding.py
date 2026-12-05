"""A non-superuser CREATEDB role and a SQL_ASCII database must both work (LOCKCAST_TEST_DSN)."""
from __future__ import annotations

import os
import subprocess
import sys

import psycopg
import pytest

from lockcast.pgconn import connect, with_dbname

DSN = os.environ.get("LOCKCAST_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")

PREFIX = "lockcast_hv"


def _admin():
    c = connect(DSN, autocommit=True)
    return c


def _drop(admin, *names):
    for n in names:
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{n}" WITH (FORCE)')
        except psycopg.Error:
            try:
                admin.execute(f'DROP DATABASE IF EXISTS "{n}"')
            except psycopg.Error:
                pass
        try:
            admin.execute(f'DROP ROLE IF EXISTS "{n}"')
        except psycopg.Error:
            pass


def _cli(args, dsn_env=None):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = os.path.join(os.path.dirname(__file__), "..", "src")
    if dsn_env:
        env.update(dsn_env)
    return subprocess.run([sys.executable, "-m", "lockcast", *args], capture_output=True, text=True, env=env)


def test_createdb_role_without_superuser_or_pg_checkpoint_can_check(tmp_path):
    """Postgres 17 made CHECKPOINT a privileged command; a plain CREATEDB role must still work."""
    admin = _admin()
    role, prod = PREFIX + "_role", PREFIX + "_prod"
    _drop(admin, role, prod)
    try:
        admin.execute(f'CREATE DATABASE "{prod}"')
        c = connect(DSN, autocommit=True, dbname=prod)
        c.execute("CREATE TABLE orders (id int, created_at timestamptz)")
        c.execute("INSERT INTO orders SELECT g, now() FROM generate_series(1, 200) g")
        c.execute("ANALYZE")
        c.close()
        admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'x' NOSUPERUSER NOCREATEDB")
        # grant createdb only; do not grant pg_checkpoint
        admin.execute(f"ALTER ROLE {role} CREATEDB")
        admin.execute(f'GRANT CONNECT ON DATABASE "{prod}" TO {role}')
        # also connect to the maintenance db
        prof = tmp_path / "p.json"
        sql = tmp_path / "i.sql"
        sql.write_text("CREATE INDEX idx_orders_created ON orders (created_at);\n")
        r = _cli(["profile", "--dsn", with_dbname(DSN, prod), "-o", str(prof), "-q"])
        assert r.returncode == 0, r.stderr
        # user=role: rebuild the twin dsn with this user. The original DSN may be a URI or keywords.
        from psycopg.conninfo import conninfo_to_dict as c2d, make_conninfo as mk
        p = c2d(DSN)
        p["user"] = role
        p["password"] = "x"
        # stay on the maintenance database in the DSN (usually postgres)
        twin = mk(**p)
        r = _cli(["check", str(sql), "--profile", str(prof), "--twin-dsn", twin, "--budget", "1s", "-q"])
        assert r.returncode == 0, r.stderr + r.stdout
        assert "permission denied" not in (r.stderr + r.stdout).lower()
    finally:
        _drop(admin, role, prod)
        admin.close()


def test_profile_and_check_on_sql_ascii_database(tmp_path):
    admin = _admin()
    name = PREFIX + "_ascii"
    _drop(admin, name)
    try:
        admin.execute(
            f'CREATE DATABASE "{name}" ENCODING \'SQL_ASCII\' TEMPLATE template0 LC_COLLATE \'C\' LC_CTYPE \'C\'')
        c = connect(DSN, autocommit=True, dbname=name)
        c.execute("CREATE TABLE orders (id int, created_at timestamptz)")
        c.execute("INSERT INTO orders SELECT g, now() FROM generate_series(1, 200) g")
        c.execute("ANALYZE")
        c.close()
        prof = tmp_path / "p.json"
        sql = tmp_path / "i.sql"
        sql.write_text("CREATE INDEX idx_orders_created ON orders (created_at);\n")
        r = _cli(["profile", "--dsn", with_dbname(DSN, name), "-o", str(prof), "-q"])
        assert r.returncode == 0, r.stderr
        import json
        keys = list(json.loads(prof.read_text())["tables"])
        assert keys == ["public.orders"], keys
        r = _cli(["check", str(sql), "--profile", str(prof), "--twin-dsn", DSN, "--budget", "1s", "-q"])
        assert r.returncode == 0, r.stderr + r.stdout
    finally:
        _drop(admin, name)
        admin.close()


def test_clone_succeeds_while_a_session_holds_the_template():
    """pgbouncer (and a forgotten session) holds the template; clone must still work."""
    from lockcast.twin import TwinBuilder
    admin = _admin()
    tmpl, dest = PREFIX + "_tmpl", PREFIX + "_dest"
    _drop(admin, tmpl, dest)
    held = None
    b = None
    try:
        admin.execute(f'CREATE DATABASE "{tmpl}"')
        held = connect(DSN, autocommit=True, dbname=tmpl)
        held.execute("SELECT 1")
        b = TwinBuilder({"database_bytes": 1}, DSN, prefix=PREFIX)
        b.clone(tmpl, dest)
        row = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dest,)).fetchone()
        assert row is not None
    finally:
        if held is not None:
            try:
                held.close()
            except Exception:
                pass
        if b is not None:
            try:
                b.drop(dest)
            except Exception:
                pass
        _drop(admin, tmpl, dest)
