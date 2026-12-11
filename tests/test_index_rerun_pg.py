"""Rerun safety and failure cleanup of concurrent index builds, on a real Postgres.

Set LOCKCAST_TEST_DSN to a superuser connection on a scratch server (never production); psql must be
on PATH. A scratch database is created and dropped. The generated file is run with psql, twice, and a
failed concurrent build is simulated with duplicate values under a unique index.
"""
import os
import shutil
import subprocess
import threading
import time

import psycopg
import pytest

from lockcast.pgconn import connect, with_dbname
from test_rewrite import rewrite

DSN = os.environ.get("LOCKCAST_TEST_DSN")
pytestmark = [pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set"),
              pytest.mark.skipif(not shutil.which("psql"), reason="psql is not installed")]

DB = "lockcast_rerun_itest"


@pytest.fixture
def db():
    admin = connect(DSN, autocommit=True)
    admin.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {DB} TEMPLATE template0")
    dsn = with_dbname(DSN, DB)
    conn = connect(dsn, autocommit=True)
    conn.execute("CREATE TABLE public.invoices (id bigint NOT NULL, ref varchar(40), status text)")
    conn.execute("INSERT INTO invoices SELECT i, md5(i::text), 'open' FROM generate_series(1, 2000) i")
    conn.execute("ALTER TABLE invoices ADD CONSTRAINT invoices_pkey PRIMARY KEY (id)")
    yield dsn, conn
    conn.close()
    admin.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
    admin.close()


def psql(dsn, sql, tmp_path, name="f.sql"):
    p = tmp_path / name
    p.write_text(sql)
    return subprocess.run(["psql", dsn, "-X", "-v", "ON_ERROR_STOP=1", "-f", str(p)],
                          capture_output=True, text=True, timeout=120)


def uncomment_cleanup(sql: str) -> str:
    """The failure-cleanup section of a generated file, with its comment markers removed."""
    section = sql[sql.index("FAILURE CLEANUP"):].splitlines()[1:]
    body = [l[3:] if l.startswith("-- ") else "" for l in section]
    start = next(i for i, l in enumerate(body) if l.startswith("SELECT"))
    return "\n".join(body[start:])


def index_state(conn, name):
    return conn.execute("SELECT c.oid, i.indisvalid, i.indisready FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE c.relname = %s", (name,)).fetchone()


def prof(toy_profile):
    # the toy profile's `invoices` is the table created above
    return toy_profile


def test_running_the_file_twice_never_drops_or_rebuilds_a_valid_index(db, toy_profile, tmp_path):
    dsn, conn = db
    sql = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", prof(toy_profile)).sql()
    r1 = psql(dsn, sql, tmp_path)
    assert r1.returncode == 0, r1.stderr
    oid1, valid1, _ = index_state(conn, "invoices_ref_idx")
    assert valid1
    r2 = psql(dsn, sql, tmp_path)
    assert r2.returncode == 0, r2.stderr
    assert "already exists, skipping" in r2.stderr
    oid2, valid2, _ = index_state(conn, "invoices_ref_idx")
    assert (oid2, valid2) == (oid1, True)                    # the same index object: not dropped, not rebuilt


def test_a_failed_concurrent_build_is_stopped_then_cleaned_up_then_rebuilt(db, toy_profile, tmp_path):
    dsn, conn = db
    conn.execute("UPDATE invoices SET ref = 'dup' WHERE id IN (1, 2)")           # makes the unique build fail
    sql = rewrite("ALTER TABLE invoices ADD CONSTRAINT invoices_ref_key UNIQUE (ref);", prof(toy_profile)).sql()
    r1 = psql(dsn, sql, tmp_path)
    assert r1.returncode != 0 and "could not create unique index" in r1.stderr
    _, valid, _ = index_state(conn, "invoices_ref_key")
    assert valid is False                                                        # the leftover is INVALID

    # an unrelated VALID index whose name looks like a leftover must survive the cleanup
    conn.execute("CREATE INDEX invoices_ref_key_ccnew ON invoices (status)")
    conn.execute("CREATE INDEX invoices_ref_key_other ON invoices (id, status)")

    # rerunning does not silently carry on with the broken index; and it drops nothing
    r2 = psql(dsn, sql, tmp_path, "again.sql")
    assert r2.returncode != 0 and "exists but is INVALID" in r2.stderr and "failure cleanup" in r2.stderr
    assert index_state(conn, "invoices_ref_key")[1] is False

    # the separate cleanup, taken from the commented section of the file, drops only the invalid one
    r3 = psql(dsn, uncomment_cleanup(sql), tmp_path, "cleanup.sql")
    assert r3.returncode == 0, r3.stderr
    assert index_state(conn, "invoices_ref_key") is None
    assert index_state(conn, "invoices_ref_key_ccnew")[1] is True
    assert index_state(conn, "invoices_ref_key_other")[1] is True
    # cleanup is harmless to run again
    assert psql(dsn, uncomment_cleanup(sql), tmp_path, "cleanup2.sql").returncode == 0
    assert index_state(conn, "invoices_ref_key_ccnew")[1] is True

    # fix the data, rerun the file: it builds and attaches the constraint
    conn.execute("UPDATE invoices SET ref = md5(id::text) WHERE id IN (1, 2)")
    r4 = psql(dsn, sql, tmp_path, "third.sql")
    assert r4.returncode == 0, r4.stderr
    assert index_state(conn, "invoices_ref_key")[1] is True
    assert conn.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'invoices_ref_key'").fetchone()[0] == 1


def test_cleanup_never_touches_valid_indexes_or_other_tables(db, toy_profile, tmp_path):
    dsn, conn = db
    sql = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", prof(toy_profile)).sql()
    assert psql(dsn, sql, tmp_path).returncode == 0
    conn.execute("CREATE SCHEMA other")
    conn.execute("CREATE TABLE other.invoices (id int, ref text)")
    conn.execute("INSERT INTO other.invoices VALUES (1, 'x'), (2, 'x')")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("CREATE UNIQUE INDEX CONCURRENTLY invoices_ref_idx ON other.invoices (ref)")
    assert index_state(conn, "invoices_ref_idx")  # (two indexes share the name, in different schemas)
    n_invalid = conn.execute("SELECT count(*) FROM pg_index WHERE NOT indisvalid").fetchone()[0]
    assert n_invalid == 1                                                        # the one on other.invoices
    r = psql(dsn, uncomment_cleanup(sql), tmp_path, "cleanup.sql")
    assert r.returncode == 0, r.stderr
    # public.invoices_ref_idx is valid and on the named table: kept. The invalid one is on another
    # table, so this cleanup does not touch it.
    assert conn.execute("SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE c.relname = 'invoices_ref_idx' AND i.indisvalid").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM pg_index WHERE NOT indisvalid").fetchone()[0] == 1


def test_cleanup_skips_an_index_that_a_running_build_is_still_creating(db, toy_profile, tmp_path):
    dsn, conn = db
    sql = rewrite("CREATE INDEX invoices_ref_idx ON invoices (ref);", prof(toy_profile)).sql()
    blocker = connect(dsn, autocommit=False)
    blocker.execute("INSERT INTO invoices VALUES (999999, 'zzz', 'open')")       # an old open transaction
    builder_err = []

    def build():
        try:
            c = connect(dsn, autocommit=True)
            c.execute("CREATE INDEX CONCURRENTLY invoices_ref_idx ON invoices (ref)")
            c.close()
        except Exception as exc:       # pragma: no cover
            builder_err.append(exc)

    th = threading.Thread(target=build)
    th.start()
    try:
        for _ in range(100):           # wait until the build shows up as in progress
            if conn.execute("SELECT count(*) FROM pg_stat_progress_create_index").fetchone()[0]:
                break
            time.sleep(0.1)
        assert index_state(conn, "invoices_ref_idx")[1] is False                 # invalid while it is being built
        r = psql(dsn, uncomment_cleanup(sql), tmp_path, "cleanup.sql")
        assert r.returncode == 0, r.stderr
        assert index_state(conn, "invoices_ref_idx") is not None                 # not dropped under the builder
    finally:
        blocker.rollback()
        th.join(timeout=60)
        blocker.close()
    assert not builder_err
    assert index_state(conn, "invoices_ref_idx")[1] is True


def test_reindex_cleanup_drops_only_an_invalid_ccnew_leftover(db, toy_profile, tmp_path):
    dsn, conn = db
    sql = rewrite("REINDEX INDEX invoices_pkey;", prof(toy_profile)).sql()
    assert psql(dsn, sql, tmp_path).returncode == 0
    assert psql(dsn, sql, tmp_path, "again.sql").returncode == 0                 # rerun is fine
    pk_oid = index_state(conn, "invoices_pkey")[0]
    # a valid index named like a leftover, and an invalid one: only the invalid one is dropped
    conn.execute("CREATE INDEX invoices_pkey_ccnew ON invoices (status)")
    conn.execute("UPDATE invoices SET ref = 'dup' WHERE id IN (1, 2)")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("CREATE UNIQUE INDEX CONCURRENTLY invoices_pkey_ccnew1 ON invoices (ref)")
    assert index_state(conn, "invoices_pkey_ccnew1")[1] is False
    r = psql(dsn, uncomment_cleanup(sql), tmp_path, "cleanup.sql")
    assert r.returncode == 0, r.stderr
    assert index_state(conn, "invoices_pkey_ccnew1") is None
    assert index_state(conn, "invoices_pkey_ccnew")[1] is True
    assert index_state(conn, "invoices_pkey")[:2] == (pk_oid, True)
