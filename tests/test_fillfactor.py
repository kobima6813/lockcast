from lockcast import fillfactor as F
from lockcast.tune import Candidate


def test_with_clause_before_where():
    s = F.with_clause("CREATE INDEX a ON public.t USING btree (x) WHERE (y = 'a where b')", 100)
    assert s == "CREATE INDEX a ON public.t USING btree (x) WITH (fillfactor = 100) WHERE (y = 'a where b')"


def test_decide_rules():
    assert F.decide("public.orders", "btree", ["created_at"], None, None, [], 0.0) == 100
    assert F.decide("public.orders", "btree", ["status"], None, None, ["UPDATE orders SET status = 'x' WHERE id = 1"], 0.0) is None
    assert F.decide("public.orders", "btree", ["a"], None, None, ["INSERT INTO public.orders VALUES (1)"], 0.0) is None
    assert F.decide("public.orders", "btree", ["a"], None, None, [], 3.5) is None
    assert F.decide("public.orders", "btree", ["a"], None, None, [], None) is None
    assert F.decide("public.orders", "btree", ["a"], None, None, [], None, assume_cold=True) == 100
    assert F.decide("public.orders", "brin", ["a"], None, None, [], 0.0) is None
    assert F.decide("public.orders", "hash", ["a"], None, None, ["DELETE FROM orders WHERE a = 1"], 0.0) == 100


def test_candidate_ddl_ff():
    c = Candidate(table="public.t", keys=["x"], where="y = 1", name="i", ff=100)
    assert c.ddl(concurrently=True) == 'CREATE INDEX CONCURRENTLY "i" ON public.t (x) WITH (fillfactor = 100) WHERE y = 1' or \
        c.ddl(concurrently=True) == "CREATE INDEX CONCURRENTLY i ON public.t (x) WITH (fillfactor = 100) WHERE y = 1"


def test_watched_rate():
    assert F.watched_rate({}, "public.t") is None
    p = {"watch": {"watch_seconds": 10, "tables": {"public.t": {"rows_written_per_s": 2.0}}}}
    assert F.watched_rate(p, "public.t") == 2.0
    assert F.watched_rate(p, "public.u") == 0.0
