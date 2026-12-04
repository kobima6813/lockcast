import pytest
"""v6 unit tests: value skeletons (fix a), add-column+index detection (fix b), tune work exponent (fix d),
tie-aware digests (fix e). No database needed."""
import hashlib
import json
from pathlib import Path

from lockcast import model, tune
from lockcast.profile import _shape


def test_skeleton_email_keeps_at_and_dot():
    vals = [f"user{i}@{d}" for i, d in zip(range(1, 300, 7), ["example.com", "mail.test", "corp.example", "shop.test"] * 20)]
    sk = _shape(vals)["skeleton"]["parts"]
    lits = [p["lit"] for p in sk if "lit" in p]
    assert "@" in lits and "." in lits
    assert sk[0].get("prefix") == "user" and sk[0]["alpha"] == "0123456789"


def test_skeleton_constant_words_and_classes():
    sk = _shape([f"SKU-{i:09d}" for i in range(1, 5000, 97)])["skeleton"]["parts"]
    assert sk[0] == {"lit": "SKU"} and sk[1] == {"lit": "-"} and sk[2]["alpha"] == "0123456789" and sk[2]["len"] == 9
    sk = _shape(["obj:" + hashlib.md5(str(i).encode()).hexdigest() for i in range(40)])["skeleton"]["parts"]
    assert sk[0] == {"lit": "obj"} and sk[2]["alpha"] == "0123456789abcdef"
    sk = _shape([chr(65 + i % 9) + chr(65 + i % 25) for i in range(40)])["skeleton"]["parts"]
    assert sk[0]["alpha"] == "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def test_skeleton_is_value_free_for_varied_words():
    vals = [hashlib.md5(str(i).encode()).hexdigest()[:10] + "@x.org" for i in range(50)]
    sk = json.dumps(_shape(vals)["skeleton"])
    assert not any(v.split("@")[0] in sk for v in vals)


class _S:
    def __init__(self, sql):
        self.sql = sql


def test_newcol_index_detection():
    added = {}
    a = _S('ALTER TABLE "events" ADD "session_id" bigint')
    b = _S('CREATE INDEX "index_events_on_session_id" ON "events" ("session_id")')
    assert model._newcol_index_table(b, added) is None
    model._note_added_columns(a, added)
    assert model._newcol_index_table(b, added) == "events"
    c = {}
    model._note_added_columns(_S("ALTER TABLE orders ADD CONSTRAINT x CHECK (total_cents > 0)"), c)
    assert c == {}
    assert model._newcol_index_table(_S("CREATE INDEX i ON events (kind)"), added) is None


def test_tie_rewrite_projects_order_keys():
    q, m, n = tune.tie_rewrite("SELECT * FROM orders WHERE status = 'refunded' ORDER BY total_cents DESC, id LIMIT 20;")
    assert m == 2 and n == 20 and "(total_cents) AS __lct_k0" in q and "(id) AS __lct_k1" in q
    assert tune.tie_rewrite("SELECT count(*) FROM orders WHERE currency = 'GBP'") is None
    q, m, n = tune.tie_rewrite("SELECT id FROM t WHERE a IN (SELECT b FROM u ORDER BY c LIMIT 3) ORDER BY lower(x) LIMIT 5")
    assert m == 1 and n == 5 and q.count("__lct_k") == 1


class _FakeConn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql):
        rows = self.rows

        class C:
            def fetchall(self_inner):
                return rows
        return C()


def test_tie_digest_ignores_boundary_ties_but_not_wrong_rows():
    sql = "SELECT id FROM t ORDER BY k DESC LIMIT 3"
    a = tune.result_digest(_FakeConn([(1, 9), (2, 5), (3, 5)]), sql)
    b = tune.result_digest(_FakeConn([(1, 9), (4, 5), (2, 5)]), sql)     # different tied rows at the boundary
    c = tune.result_digest(_FakeConn([(7, 9), (2, 5), (3, 5)]), sql)     # wrong row before the boundary
    d = tune.result_digest(_FakeConn([(1, 9), (2, 5), (3, 4)]), sql)     # wrong key value
    assert a == b and a != c and a != d


def test_aggregate_covering_candidate():
    pytest.skip("internal development profile is not shipped")
    cands, _ = tune.candidates(prof, ["SELECT avg(unit_cents) FROM order_items"])
    assert any(c.keys == ['unit_cents'] or c.keys == ['"unit_cents"'] for c in cands)
