"""Direct leaf synthesis is opt-in for one simple agent action, and still checks real constraints."""
from __future__ import annotations

from copy import deepcopy
import os
from uuid import uuid4

import pytest

from lockcast.engine import Engine, Options, Policy
from lockcast.partition_seed import trial_profile
from lockcast.pgconn import connect, with_dbname
from lockcast.profile import collect
from lockcast.sqlsplit import split_statements

DSN = os.environ.get("LOCKCAST_TEST_DSN")
PARENT = "public.events"
LEAF = "public.events_a"


def trial(stmt, verified=True):
    profile = {"tables": {
        PARENT: {"kind": "p"}, LEAF: {"kind": "r", "is_partition": True, "partition_of": PARENT},
        "public.other": {"kind": "r"},
    }}
    copy = deepcopy(profile)
    result = trial_profile(profile, split_statements(stmt), verified)
    assert profile == copy
    assert result["tables"]["public.other"] == profile["tables"]["public.other"]
    return result["tables"][LEAF].get("_lc_seed_parent")


@pytest.mark.parametrize("stmt", [
    "SELECT id, payload FROM events WHERE id=5",
    "ALTER TABLE public.events ADD COLUMN source text",
    "ALTER TABLE events ADD x boolean NULL, ADD y text[]",
    "CREATE INDEX events_i ON events(id)",
    "SELECT payload FROM events_a WHERE id=5",
    "CREATE INDEX events_i ON events_a(id)",
])
def test_only_requested_family_is_marked(stmt):
    assert trial(stmt) == trial(stmt, verified=False) == PARENT


@pytest.mark.parametrize("stmt", [
    "ALTER TABLE other ADD COLUMN x text",
    "SELECT count(*) FROM other",
    "ALTER TABLE events DETACH PARTITION events_a",
    "ALTER TABLE events ADD COLUMN x text, DROP COLUMN payload",
    "ALTER TABLE events ADD x text NOT NULL DEFAULT 'x'",
    "ALTER TABLE events ADD x int GENERATED ALWAYS AS (id+1) STORED",
    "CREATE UNIQUE INDEX e ON events(id)",
    "UPDATE events SET payload=''",
    "UPDATE events_a SET payload=''",
    "DELETE FROM events", "DELETE FROM events_a",
    "TRUNCATE events", "TRUNCATE events_a",
    "ALTER TABLE events DROP COLUMN payload", "ALTER TABLE events_a DROP COLUMN payload",
    "ALTER TABLE events RENAME TO old_events",
    "DROP TABLE events CASCADE", "DROP TABLE events_a",
    "INSERT INTO events VALUES (1)",
    "SELECT id FROM events; DELETE FROM events_a",
])
def test_destructive_or_complex_batches_do_not_change_synthesis(stmt):
    assert trial(stmt) is None


def test_aggregate_does_not_mask_unverified_profile_mismatches():
    assert trial("SELECT count(*) FROM events", verified=False) is None
    assert trial("SELECT count(*) FROM events", verified=True) == PARENT


@pytest.mark.skipif(not DSN, reason="requires a disposable PostgreSQL instance")
@pytest.mark.parametrize("key,kind,left,right,expr", [
    ("id bigint", "HASH(id)", "WITH (MODULUS 2, REMAINDER 0)", "WITH (MODULUS 2, REMAINDER 1)", "i"),
    ("id int", "RANGE(id)", "FROM (-2000) TO (-1000)", "FROM (-1000) TO (0)", "-i * 3"),
    ("id integer", "LIST(id)", "IN (711,712)", "IN (900)", "CASE WHEN i%2=0 THEN 711 ELSE 900 END"),
    ("id text", "LIST(id)", "IN ('west','we''st')", "IN ('east')", "CASE WHEN i%2=0 THEN 'west' ELSE 'east' END"),
    ("id date", "RANGE(id)", "FROM ('1980-01-01') TO ('1980-02-01')",
     "FROM ('1980-02-01') TO ('1980-03-01')", "date '1980-01-01' + i%60"),
    ("id timestamptz", "RANGE(id)", "FROM ('1980-01-01') TO ('1980-02-01')",
     "FROM ('1980-02-01') TO ('1980-03-01')", "date '1980-01-01' + i%60"),
])
def test_real_partition_sizes(key, kind, left, right, expr):
    name = "lc_leaf_" + uuid4().hex[:12]
    dsn = with_dbname(DSN, name)
    with connect(DSN) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        try:
            with connect(dsn) as source:
                source.execute(f"""
                    CREATE TABLE events({key} NOT NULL, payload text) PARTITION BY {kind};
                    CREATE TABLE events_a PARTITION OF events FOR VALUES {left};
                    CREATE TABLE events_b PARTITION OF events FOR VALUES {right};
                    INSERT INTO events SELECT {expr}, 'row' || i FROM generate_series(1,600) i;
                    ANALYZE;
                """)
            profile = collect(dsn, redact="all")
            stmt = "CREATE INDEX events_id_idx ON events (id)"
            marked = trial_profile(profile, split_statements(stmt), True)
            options = Options(speed_factor=1, repeats=1, pace=False, manage_server=False, fix=False,
                              policy=Policy(max_block_s=10))
            engine = Engine(marked, DSN, options)
            result = engine.check([("index.sql", stmt)])
            seed = engine._seed
            assert seed.got == seed.rows == {LEAF: 200, "public.events_b": 200}
            assert not seed.warnings
            assert result.verdict == "safe" and result.twin["steps"]
            assert not any("left empty" in w or "row counts off" in w for w in result.warnings)
        finally:
            admin.execute(f"DROP DATABASE {name}")
