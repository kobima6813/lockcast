"""Unique text keys follow production's physical order (pg_stats.correlation), so a unique index build on the twin sorts
data of the same kind as production's. No database needed."""
import copy
import json
import math
import os

from lockcast.synth import TableSynth

PROF = json.load(open(os.path.join(os.path.dirname(__file__), "data", "action_sim.profile.json")))


def _synth(corr, n=1000, unique=("email",)):
    t = copy.deepcopy(PROF["tables"]["public.users"])
    for c in t["columns"]:
        if c["name"] == "email":
            c["stats"]["correlation"] = corr
    t["indexes"] = list(t.get("indexes", [])) + [{"name": "u", "bytes": 0, "unique": True, "primary": False, "valid": True,
                                                    "def": "", "method": "btree", "cols": list(unique), "partial": False,
                                                    "has_expr": False}]
    return TableSynth("public.users", t, n, 2_000_000, {}, {})


import pytest


@pytest.fixture
def experimental(monkeypatch):
    monkeypatch.setenv("LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER", "1")


def test_default_model_is_the_validated_one_row_order_even_at_low_correlation(monkeypatch):
    monkeypatch.delenv("LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER", raising=False)
    for corr in (-0.39, 0.0, 0.5, 1.0, None):
        assert "% 1000 + 1" not in _synth(corr).cols["email"].expr("i"), corr


def test_cli_flag_switches_it_on(monkeypatch):
    from lockcast import cli
    monkeypatch.delenv("LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER", raising=False)
    monkeypatch.setattr(cli, "cmd_check", lambda a: 0)
    cli.main(["check", "--experimental-unique-order", "x.sql"])
    assert os.environ.get("LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER") == "1"
    monkeypatch.delenv("LOCKCAST_EXPERIMENTAL_UNIQUE_ORDER", raising=False)


def test_low_correlation_gets_a_permutation(experimental):
    sy = _synth(-0.39)
    sql = sy.cols["email"].expr("i")
    assert "% 1000 + 1" in sql and "enc(" in sql


def test_high_correlation_or_no_statistic_keeps_row_order(experimental):
    for corr in (1.0, -0.95, 0.9, None):
        sql = _synth(corr).cols["email"].expr("i")
        assert "% 1000 + 1" not in sql, corr


def test_permutation_is_a_bijection_for_awkward_sizes(experimental):
    for n in (5, 10, 97, 100, 1000, 4096, 100_000, 99_991):
        sy = _synth(0.0, n=n)
        sql = sy.cols["email"].expr("i")
        assert f"% {n} + 1" in sql
        a = int(sql.split("* ")[1].split(")")[0])
        assert math.gcd(a, n) == 1 and 1 < a < n
        assert sorted(((i - 1) * a) % n + 1 for i in range(1, n + 1)) == list(range(1, n + 1))
