"""v10 unit tests: duplicate-probe derivation and queries, exact pg_sleep, smaller default twin, CPU clamp."""
from types import SimpleNamespace as NS

from lockcast.dupprobe import derive_unique, queries
from lockcast.engine import Options, _exact_sleep


def test_derive_unique_index_with_predicate_and_expression():
    d = derive_unique("CREATE UNIQUE INDEX x ON users (lower(email), plan_id DESC) WHERE is_active")
    assert d["table"] == '"users"' and d["where"] == "is_active"
    assert d["cols"] == [None, "plan_id"] and len(d["keys"]) == 2 and "DESC" not in d["keys"][1]
    q = queries(d, None)
    assert "GROUP BY" in q and "HAVING count(*) > 1 LIMIT 1" in q and "IS NOT NULL" in q and "(is_active)" in q


def test_derive_unique_constraint_and_pk():
    d = derive_unique("ALTER TABLE orders ADD CONSTRAINT k UNIQUE (user_id, created_at)")
    assert d["cols"] == ["user_id", "created_at"] and not d["pk"]
    p = derive_unique("ALTER TABLE orders ADD PRIMARY KEY (external_ref)")
    assert p["pk"] and "IS NOT NULL" not in queries(p, None)
    assert "TABLESAMPLE SYSTEM (5)" in queries(d, 5.0)


def test_derive_unique_ignores_non_unique():
    assert derive_unique("CREATE INDEX x ON users (email)") is None
    assert derive_unique("ALTER TABLE users ADD CONSTRAINT c CHECK (plan_id > 0)") is None
    assert derive_unique("ALTER TABLE users ADD CONSTRAINT u UNIQUE USING INDEX users_email_key") is None
    d = derive_unique("CREATE UNIQUE INDEX CONCURRENTLY x ON events (ip)")
    assert d is not None                     # CIC unique also fails on duplicates


def test_exact_sleep_is_not_scaled():
    fc = NS(sql="SELECT pg_sleep(0.95)", error=None, seconds=1.25, lo=1.0, hi=1.5, probe=None, notes=[])
    other = NS(sql="LOCK TABLE users IN SHARE MODE", error=None, seconds=0.001, lo=0.0, hi=0.01, probe=None, notes=[])
    _exact_sleep([fc, other])
    assert abs(fc.seconds - 0.952) < 1e-9 and fc.lo == 0.95 and fc.hi < 0.97 and fc.probe["exact"]
    assert other.seconds == 0.001 and other.probe is None


def test_smaller_default_twin():
    assert Options().budget_fraction == 0.02


def test_batched_loop_step_is_parsed():
    from lockcast.model import _LC_STEP
    m = _LC_STEP.search("DECLARE\n  _lc_lo bigint;\n  _lc_step bigint := 4883;\nBEGIN")
    assert m and int(m.group(1)) == 4883


def test_cli_twin_fraction_default_matches_engine():
    import inspect
    from lockcast import cli
    assert "Options.budget_fraction" in inspect.getsource(cli)


def test_short_text_is_not_parseable_but_full_is():
    from lockcast.dupprobe import derive_unique
    from lockcast.sqlsplit import split_statements
    sql = 'ALTER TABLE "order_items" ADD CONSTRAINT "order_items_order_id_product_id_unique" UNIQUE ("order_id", "product_id");'
    st = split_statements(sql)[0]
    assert derive_unique(st.sql)["cols"] == ["order_id", "product_id"]
    assert st.short.endswith("...")          # the display text is cut: the engine must parse st.sql


def test_intent_expression_unique_key_asserts_column():
    from pglast import parse_sql
    from lockcast.intent import _colrefs
    n = parse_sql("CREATE UNIQUE INDEX x ON orders (lower(external_ref))")[0].stmt
    assert _colrefs(n.indexParams[0].expr) == {"external_ref"}
