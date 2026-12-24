"""Hash routing can conserve the seed total and still skew its leaf counts."""
import os
from copy import deepcopy

import pytest

from lockcast.engine import Engine, Options
from lockcast.gate import Gate
from lockcast.pgconn import connect, scalar
from lockcast.twin import BuiltTwin, _hash_redistributions

A, B = "public.h_events_0", "public.h_events_1"
PARENT = "public.h_events"
WANT = {A: 200, B: 200}
GOT = {A: 113, B: 287}
DSN = os.getenv("LOCKCAST_TEST_DSN")


@pytest.fixture
def shop(toy_profile):
    table = toy_profile["tables"]["public.accounts"]
    parent = deepcopy(table)
    parent.update(name="h_events", kind="p", rows=2000, indexes=[], constraints=[], columns=parent["columns"][:1])
    parent["columns"][0]["stats"].update(hist=None, redacted=True)
    tables = {"public.accounts": table, PARENT: parent}
    pre = """
        CREATE TABLE accounts(id bigint NOT NULL, email text NOT NULL, region text);
        CREATE TABLE h_events(id bigint NOT NULL) PARTITION BY HASH(id);
    """
    for i, name in enumerate((A, B)):
        bound = f"FOR VALUES WITH (modulus 2, remainder {i})"
        pre += f"CREATE TABLE {name} PARTITION OF h_events {bound};"
        tables[name] = dict(parent, name=name.split(".")[1], kind="r", rows=1000,
                            is_partition=True, partition_of=PARENT, partition_bound=bound)
    toy_profile["tables"] = tables
    toy_profile["schema"] = {"pre_data": pre, "post_data": "ALTER TABLE accounts ADD PRIMARY KEY(id);"}
    return toy_profile


@pytest.mark.parametrize(("got", "routed"), [
    ({A: 113, B: 286}, {A, B}),  # lost one row
    ({A: 113, B: 288}, {A, B}),  # unexplained extra row
    ({A: 400}, {A, B}),          # missing count
    (GOT, {B}),                  # one insert not proven
    (GOT, set()),
])
def test_unexplained_counts_are_not_scoped(shop, got, routed):
    assert not _hash_redistributions(shop["tables"], WANT, got, routed)


def test_routing_into_an_initially_empty_sibling_needs_its_count(shop):
    tables = shop["tables"]
    tables[B]["rows"] = 0
    assert _hash_redistributions(tables, {A: 200}, {A: 80, B: 120}, {A}) == {A, B}
    assert not _hash_redistributions(tables, {A: 200}, {A: 80}, {A})


def test_unknown_parent_cannot_explain_an_equal_family_total(shop):
    tables = shop["tables"]
    tables.pop(PARENT)
    assert not _hash_redistributions(tables, WANT, GOT, {A, B})


def test_two_families_cannot_compensate_for_each_other(shop):
    tables = shop["tables"]
    tables["public.other"] = dict(tables[PARENT], name="other")
    want, got = dict(WANT), dict(GOT)
    for k in (A, B):
        peer = k.replace("h_events", "other")
        tables[peer] = dict(tables[k], name=peer.split(".")[1], partition_of="public.other")
        want[peer], got[peer] = WANT[k], GOT[k]
    assert _hash_redistributions(tables, want, got, set(want)) == set(want)
    got[A] -= 1
    assert _hash_redistributions(tables, want, got, set(want)) == set(want) - {A, B}
    got["public.other_0"] += 1
    assert not _hash_redistributions(tables, want, got, set(want))


@pytest.mark.parametrize("altered", [
    {"is_partition": False}, {"partition_bound": "FOR VALUES IN ('WITH (modulus 2')"},
    {"kind": "p"}, {"partition_of": "public.unknown"},
])
def test_inconsistent_or_mixed_bounds_keep_warning(shop, altered):
    tables = shop["tables"]
    tables[A].update(altered)
    assert not _hash_redistributions(tables, WANT, GOT, {A, B})


def test_fk_and_observed_targets_retain_family_and_global_warnings(shop):
    seed = BuiltTwin("seed", WANT, 0, {}, ["counts", "server"], 0, got=GOT, bound_warnings={0: [A, B]})
    assert seed.discovery_warnings(shop, {"public.accounts"}) == ["server"]
    for k in (A, B, PARENT):
        assert seed.discovery_warnings(shop, {k}) == ["counts", "server"]
    shop["tables"]["public.accounts"]["constraints"].append({"type": "f", "ref_table": PARENT})
    assert seed.discovery_warnings(shop, {"public.accounts"}) == ["counts", "server"]


@pytest.mark.skipif(not DSN, reason="requires a disposable LOCKCAST_TEST_DSN")
def test_hash_skew_is_only_scoped_on_unrelated_seed_discovery(shop):
    with connect(DSN) as admin:
        shop["server_version_num"] = int(scalar(admin, "SHOW server_version_num"))
    sql = "ALTER TABLE accounts ADD COLUMN note2 text"
    engine = Engine(shop, DSN, Options(speed_factor=1, repeats=1, pace=False, manage_server=False, fix=False))
    developer = engine.check([("add.sql", sql)])
    assert developer.verdict == "safe"
    assert any("row counts off" in w for w in developer.warnings)
    assert engine._seed.got[A] + engine._seed.got[B] == 400
    assert any(set(keys) == {A, B} for keys in engine._seed.bound_warnings.values())
    gate = Gate(shop, DSN, budget=10)
    result = gate(sql)
    assert result["decision"] == "allow" and result["rehearsal"] == "measured", result
    assert result["twin_warnings"] == 0
    for key in (PARENT, A):
        result = gate(f"SELECT count(*) FROM {key}")
        assert result["decision"] == "block" and result["verdict"] == "unverified", result
        assert result["twin_warnings"] > 0
    result = gate("DELETE FROM accounts")
    assert result["decision"] == "block" and result["verdict"] == "dangerous", result
    assert result["alternative"]["status"] == "rehearsed"
