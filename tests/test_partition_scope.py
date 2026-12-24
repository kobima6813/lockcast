"""Discovery reads all tables. Only an unrelated seed partition miss is non-blocking."""
from copy import deepcopy
import os

import pytest

from lockcast.engine import Engine, Options, _discovery_targets, make_units
from lockcast.gate import Gate
from lockcast.pgconn import connect, scalar
from lockcast.runner import LockObs, RunResult, StmtRun
from lockcast.twin import BuiltTwin


@pytest.fixture
def shop(toy_profile):
    tables = toy_profile["tables"]
    accounts = tables["public.accounts"]
    accounts["rows"] = 100
    # Generated ids are in [1, 1000]. Both partitions deliberately require
    # other ranges, so the seed fails two bounds and one count comparison.
    parent = deepcopy(accounts)
    parent.update(name="events", kind="p", rows=200, indexes=[], constraints=[], columns=parent["columns"][:1])
    tables = {"public.accounts": accounts, "public.events": parent}
    pre = """
        CREATE TABLE accounts(id bigint NOT NULL, email text NOT NULL, region text);
        CREATE TABLE events(id bigint NOT NULL) PARTITION BY RANGE(id);
    """
    for i in (1, 2):
        name = f"part_{i}"
        bound = f"FOR VALUES FROM ({i * 1000000}) TO ({(i+1) * 1000000})"
        pre += f"CREATE TABLE {name} PARTITION OF events {bound};"
        tables[f"public.{name}"] = dict(parent, name=name, kind="r", rows=100, is_partition=True,
                                         partition_of="public.events", partition_bound=bound)
    toy_profile["tables"] = tables
    toy_profile["schema"] = {"pre_data": pre, "post_data": "ALTER TABLE accounts ADD PRIMARY KEY(id);"}
    return toy_profile


def test_only_structured_bound_and_count_notices_are_scoped(shop):
    # Intentionally identical text. The strings are diagnostic only.
    seed = BuiltTwin("seed", {}, 0, {}, ["bound", "bound", "counts", "counts"], 0,
                     bound_warnings={0: ["public.part_1"], 2: ["public.part_1"]})
    assert seed.discovery_warnings(shop, {"public.accounts"}) == ["bound", "counts"]
    for ref in ("public.events", "public.part_1", "public.part_2"):
        assert seed.discovery_warnings(shop, {ref}) == seed.warnings
    # A foreign key can need the missing data even when SQL does not mention it.
    shop["tables"]["public.accounts"]["constraints"].append({"type": "f", "ref_table": "public.events"})
    assert seed.discovery_warnings(shop, {"public.accounts"}) == seed.warnings


@pytest.mark.parametrize("sql", [
    "ALTER TABLE events ADD COLUMN z text",
    "CREATE INDEX CONCURRENTLY i ON events(id)",
    "COMMENT ON COLUMN public.events.id IS 'key'",
    "COMMENT ON TABLE events IS 'test'",
    "COMMENT ON CONSTRAINT c ON events IS 'test'",
    "DROP TABLE events",
    "SELECT count(*) FROM events",
])
def test_direct_targets_visible_without_sampled_locks(sql):
    units = make_units([("proposal", sql)], "auto", raw=True)
    assert "public.events" in _discovery_targets(units, [])


def test_implicit_references_count_too():
    lock = LockObs("public.events", "public.events", "p", "AccessShareLock", 0.001, True)
    result = RunResult([StmtRun(1, tuples={"public.part_1": {"read": 1}}, locks=[lock])], [], False, 0.01)
    assert _discovery_targets([], [result]) == {"public.part_1", "public.events"}


def test_measured_warnings_always_block(shop):
    engine = Engine(shop, "unused", Options(raw_sql=True, speed_factor=1))
    for i in range(3):
        twins = [BuiltTwin("db", {}, 0, {}, [], 0, got={}) for _ in range(3)]
        twins[i].warnings = ["failed"]
        twins[i].bound_warnings = {0: ["public.part_1"]}
        engine.warnings.clear()
        engine._integrity_gate([], {"twins": twins[:2], "full": {"twin": twins[2]}})
        assert engine.warnings == ["twin: failed"]


DSN = os.getenv("LOCKCAST_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="requires a disposable LOCKCAST_TEST_DSN")
def test_real_discovery_misses_do_not_poison_other_tables(shop):
    with connect(DSN) as admin:
        shop["server_version_num"] = int(scalar(admin, "SHOW server_version_num"))
    count = "SELECT count(*) FROM accounts"
    # Developer diagnostics still include every discovery warning.
    opts = Options(speed_factor=1, repeats=1, pace=False, manage_server=False, fix=False)
    report = Engine(shop, DSN, opts).check([("safe.sql", count)])
    assert report.verdict == "safe"
    assert sum("partition bound" in w for w in report.warnings) == 2
    assert any("row counts off" in w for w in report.warnings)
    gate = Gate(shop, DSN, budget=10)
    for sql in [count, "ALTER TABLE accounts ADD COLUMN note text", "CREATE INDEX i ON accounts(email)"]:
        result = gate(sql)
        assert result["decision"] == "allow" and result["rehearsal"] == "measured", result
        assert result["twin_warnings"] == 0
    for sql in ["SELECT count(*) FROM events", "SELECT count(*) FROM part_1"]:
        result = gate(sql)
        assert result["decision"] == "block" and result["verdict"] == "unverified" and result["twin_warnings"] > 0, result
    blocked = gate("DELETE FROM accounts")
    assert blocked["verdict"] == "dangerous" and blocked["decision"] == "block"
    assert blocked["alternative"]["status"] == "rehearsed"
    # Server-level issues remain a reason to block even on an unrelated table.
    shop["server_version_num"] += 10000
    result = gate(count)
    assert result["decision"] == "block" and result["twin_warnings"] > 0, result
