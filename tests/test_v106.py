"""v0.10.6: F1 twin integrity (enc() overflow fix, 'unverified' gate, real-world synthesis regression),
F2 rehearsal budget sized by the touched tables, F3 no M2 override above 10x growth, F4 strict secondary verdict.

Unit tests run anywhere; the database tests need LOCKCAST_TEST_DSN (a scratch superuser server, never production)."""
import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from lockcast import idxsplit
from lockcast.engine import Engine, FileReport, Options, Policy, worst_verdict
from lockcast.twin import BuiltTwin, TwinPlan, integrity_shortfall

DSN = os.environ.get("LOCKCAST_TEST_DSN")
needs_db = pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")
DATA = Path(__file__).with_name("data")


# ---------------------------------------------------------------- unit: verdict order, integrity, strict

def test_verdict_order_puts_unverified_between_borderline_and_dangerous():
    assert worst_verdict(["safe", "borderline"]) == "borderline"
    assert worst_verdict(["safe", "unverified", "borderline"]) == "unverified"
    assert worst_verdict(["unverified", "dangerous"]) == "dangerous"
    assert worst_verdict(["dangerous", "fails"]) == "fails"
    assert worst_verdict([]) == "safe"


def _tw(rows, got):
    return BuiltTwin(dbname="x", rows=rows, bytes=0, table_bytes={}, warnings=[], seconds=0.0, got=got)


def test_integrity_shortfall_flags_empty_and_short_tables_only():
    tw = _tw({"public.a": 1000, "public.b": 1000, "public.c": 1000, "public.d": 0},
             {"public.a": 0, "public.b": 979, "public.c": 980})
    assert integrity_shortfall(tw) == {"public.a": (0, 1000), "public.b": (979, 1000)}
    assert integrity_shortfall(_tw({"public.a": 10}, None)) == {}


def _engine(**kw):
    e = Engine.__new__(Engine)
    e.opt = Options(policy=Policy(), **kw)
    e.warnings = []
    e.log = lambda *a: None
    return e


def _rep(verdict, eps=()):
    return FileReport(path="m.sql", tx_mode="file", verdict=verdict, statements=[], episodes=list(eps), findings=[])


def test_integrity_gate_turns_safe_and_dangerous_into_unverified_but_keeps_fails():
    e = _engine()
    m = {"twins": [_tw({"public.statuses": 80000, "public.accounts": 2000}, {"public.statuses": 0, "public.accounts": 2000})]}
    reps = [_rep("safe"), _rep("dangerous"), _rep("fails")]
    e._integrity_gate(reps, m)
    assert [r.verdict for r in reps] == ["unverified", "unverified", "fails"]
    assert reps[0].integrity == {"public.statuses": [0, 80000]}
    assert any(f.code == "twin-integrity" for f in reps[0].findings)
    assert m["integrity"] == {"public.statuses": (0, 80000)}


def test_integrity_gate_is_silent_when_every_table_loaded():
    e = _engine()
    m = {"twins": [_tw({"public.statuses": 80000}, {"public.statuses": 80000})],
         "full": {"twin": _tw({"public.statuses": 4000000}, {"public.statuses": 3990000})}}
    reps = [_rep("safe")]
    e._integrity_gate(reps, m)
    assert reps[0].verdict == "safe" and reps[0].integrity is None and m["integrity"] == {}


def test_integrity_gate_checks_the_full_size_rehearsal_twin_too():
    e = _engine()
    m = {"twins": [_tw({"public.t": 100}, {"public.t": 100})],
         "full": {"twin": _tw({"public.t": 4000000}, {"public.t": 0})}}
    reps = [_rep("dangerous")]
    e._integrity_gate(reps, m)
    assert reps[0].verdict == "unverified"


def _ep(seconds, hi, table="public.t", blocks="write"):
    return SimpleNamespace(seconds=seconds, lo=seconds / 2, hi=hi, table=table, blocks=blocks, wait=None)


def test_strict_verdict_judges_by_upper_end_and_never_softens():
    e = _engine()
    assert e._strict_verdict(_rep("safe", [_ep(0.6, 1.4)])) == "dangerous"
    assert e._strict_verdict(_rep("safe", [_ep(0.3, 0.8)])) == "safe"
    assert e._strict_verdict(_rep("borderline", [_ep(0.9, 1.2)])) == "dangerous"
    for v in ("dangerous", "unverified", "fails"):
        assert e._strict_verdict(_rep(v, [_ep(0.1, 0.2)])) == v


# ---------------------------------------------------------------- unit: F2 rehearsal budget

def _rehearsal_engine(profile, max_rehearsal_bytes=4 << 30):
    e = _engine(max_rehearsal_bytes=max_rehearsal_bytes)
    e.profile = profile
    built = {}

    class B:
        version = 170000

        def build(self, rows, label):
            built["rows"] = dict(rows)
            return BuiltTwin(dbname="full", rows=rows, bytes=1, table_bytes={}, warnings=[], seconds=0.0, got=dict(rows))

    e.builder = B()
    e._run_units = lambda *a, **k: []
    return e, built


def _plan(rows):
    return TwinPlan(touched=["public.invoices"], closure=["public.invoices"], fraction=0.02, steps=[rows],
                    est_bytes=0, budget_bytes=0, small_rows=50000)


def test_rehearsal_budget_follows_the_touched_table_not_the_database_share(toy_profile):
    # invoices: 2M rows x 130 B = 260 MB; 5% of a 300 MB database = 15 MB -> v0.10.5 could not rehearse it
    cfg = {"budget_fraction": 0.05, "budget_margin": 0.95, "min_fraction": 0.5, "reps": 1, "max_reps": 1}
    e, built = _rehearsal_engine(toy_profile)
    m = {"plan": _plan({"public.invoices": 40000})}
    assert e.rehearse_full([], m, cfg) == 1
    assert built["rows"]["public.invoices"] >= 0.99 * 2_000_000
    assert m["full"]["fraction"] > 0.99


def test_rehearsal_budget_is_capped(toy_profile):
    cfg = {"budget_fraction": 0.05, "budget_margin": 0.95, "min_fraction": 0.5, "reps": 1, "max_reps": 1}
    e, built = _rehearsal_engine(toy_profile, max_rehearsal_bytes=50 << 20)   # 50 MB cap < half of 260 MB
    assert e.rehearse_full([], {"plan": _plan({"public.invoices": 40000})}, cfg) == 0
    assert "rows" not in built


# ---------------------------------------------------------------- unit: F3 M2 growth cap

class _Conn:
    def execute(self, *a, **k):
        return None

    def close(self):
        pass


def _fc(sql):
    return SimpleNamespace(error=None, probe=None, full_sql=sql, sql=sql, seconds=1.2, lo=0.8, hi=1.8, notes=[])


def test_m2_does_not_override_above_10x_growth(monkeypatch):
    monkeypatch.setattr(idxsplit, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(idxsplit, "measure", lambda *a, **k: {"predicted_s": 0.012, "median": {}, "reps": 2})
    big, small = _fc("CREATE INDEX i ON public.t (a)"), _fc("CREATE INDEX j ON public.u (a)")
    idxsplit.apply_to_forecasts([big, small], "x", {"public.t": 80000, "public.u": 80000},
                                {"public.t": 4000000, "public.u": 400000}, 1.0)
    assert big.seconds == 1.2 and "not applied" in big.notes[0]          # 50x: ladder stands
    assert small.seconds == pytest.approx(0.012 * 5) and big.probe is None  # 5x: M2 applies


def test_m2_growth_cap_can_be_disabled(monkeypatch):
    monkeypatch.setattr(idxsplit, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(idxsplit, "measure", lambda *a, **k: {"predicted_s": 0.012, "median": {}, "reps": 2})
    fc = _fc("CREATE INDEX i ON public.t (a)")
    idxsplit.apply_to_forecasts([fc], "x", {"public.t": 80000}, {"public.t": 4000000}, 1.0, max_growth=None)
    assert fc.seconds == pytest.approx(0.6)


# ---------------------------------------------------------------- database: enc() and real-world synthesis

@needs_db
def test_enc_handles_long_unique_keys_without_overflow():
    from lockcast.pgconn import connect, with_dbname
    from lockcast.sqlsplit import split_statements
    from lockcast.synth import HELPERS
    admin = connect(DSN, autocommit=True)
    db = "lockcast_t106_enc"
    admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {db} TEMPLATE template0")
    try:
        c = connect(with_dbname(DSN, db), autocommit=True)
        for st in split_statements(HELPERS):
            c.execute(st.sql)
        for ln, alpha in ((64, "0123456789abcdef"), (31, "0123456789abcdefghijklmnopqrstuvwxyz"),
                          (60, "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"), (6, "0123456789")):
            n, d, lmin, lmax = c.execute(
                "SELECT count(*), count(DISTINCT x), min(length(x)), max(length(x)) FROM "
                "(SELECT _lockcast.enc(i, %s, %s) x FROM generate_series(1, 20000) i) s", (ln, alpha)).fetchone()
            assert (n, d, lmin, lmax) == (20000, 20000, ln, ln)
        # short keys are the exact base-N digits, as before
        assert c.execute("SELECT _lockcast.enc(255, 4, '0123456789abcdef')").fetchone()[0] == "00ff"
        c.close()
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        admin.close()


def _load_profile(name):
    with gzip.open(DATA / f"realworld_{name}.profile.json.gz", "rt") as fh:
        return json.load(fh)


@needs_db
@pytest.mark.parametrize("name", ["mastodon", "chatwoot", "gitlab"])
def test_every_table_of_the_realworld_profiles_synthesizes(name):
    """Regression for the Part C misses: a twin table left empty must never pass silently."""
    from lockcast.twin import TwinBuilder, loadable
    prof = _load_profile(name)
    rows = {k: int(min(max(t["rows"], 0), 1000)) for k, t in prof["tables"].items() if loadable(t) and t["rows"] >= 1}
    b = TwinBuilder(prof, DSN, prefix=f"lockcast_t106_{name[:4]}")
    try:
        tw = b.build(rows, "all")
        empty = [w for w in tw.warnings if "left empty" in w]
        assert empty == []
        assert integrity_shortfall(tw) == {}
        assert sum(1 for k, n in tw.got.items() if rows.get(k) and n == 0) == 0
    finally:
        b.cleanup(keep_twins=False)


# ---------------------------------------------------------------- database: engine end to end

PRE = """
CREATE TABLE public.accounts (id bigint NOT NULL, name text);
CREATE TABLE public.tokens (id bigint NOT NULL, account_id bigint NOT NULL, token character varying(64) NOT NULL,
    created_at timestamptz NOT NULL);
"""
POST = """
ALTER TABLE ONLY public.accounts ADD CONSTRAINT accounts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.tokens ADD CONSTRAINT tokens_pkey PRIMARY KEY (id);
CREATE UNIQUE INDEX tokens_token_key ON public.tokens USING btree (token);
"""
LOAD = """
INSERT INTO accounts SELECT i, 'n' || i FROM generate_series(1, 2000) i;
INSERT INTO tokens SELECT i, 1 + i % 2000, encode(sha256(i::text::bytea), 'hex'),
       timestamptz '2021-01-01' + i * interval '1 minute' FROM generate_series(1, 120000) i;
"""
EPROD = "lockcast_t106_prod"
EPREFIX = "lockcast_t106e"


@pytest.fixture(scope="module")
def tokprod():
    from lockcast import profile as P
    from lockcast.pgconn import connect, with_dbname
    admin = connect(DSN, autocommit=True)
    admin.execute(f"DROP DATABASE IF EXISTS {EPROD} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {EPROD} TEMPLATE template0")
    dsn = with_dbname(DSN, EPROD)
    c = connect(dsn, autocommit=True)
    for part in (PRE, LOAD, POST):
        c.execute(part)
    c.execute("VACUUM (FREEZE, ANALYZE)")
    c.close()
    prof = P.collect(dsn, schema_pre=PRE, schema_post=POST)
    yield prof
    for (n,) in admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (EPREFIX + "%",)).fetchall():
        admin.execute(f'DROP DATABASE IF EXISTS "{n}" WITH (FORCE)')
    admin.execute(f"DROP DATABASE IF EXISTS {EPROD} WITH (FORCE)")
    admin.close()


def _check(prof, sql):
    opt = Options(prefix=EPREFIX, tx_mode="file", fix=False, keep=False, repeats=2, small_rows=5_000,
                  policy=Policy(max_block_s=1.0))
    rep = Engine(prof, DSN, opt).check([("m.sql", sql)])
    return rep, rep.files[0]


@needs_db
def test_table_with_a_64_hex_unique_token_now_loads(tokprod):
    rep, fr = _check(tokprod, "CREATE INDEX tokens_account_idx ON tokens (account_id);")
    assert fr.verdict in ("safe", "borderline", "dangerous")
    assert fr.integrity is None and not rep.twin.get("integrity")
    assert not [w for w in rep.warnings if "left empty" in w]
    assert fr.verdict_strict in ("safe", "borderline", "dangerous") and rep.verdict_strict is not None


@needs_db
def test_an_unloadable_touched_table_gives_unverified(tokprod, monkeypatch):
    import lockcast.twin as T
    real = T.TableSynth

    def broken(key, *a, **k):
        if key == "public.tokens":
            raise T.Unsupported("forced by the test")
        return real(key, *a, **k)

    monkeypatch.setattr(T, "TableSynth", broken)
    rep, fr = _check(tokprod, "CREATE INDEX tokens_account_idx2 ON tokens (account_id);")
    assert fr.verdict == "unverified" and rep.verdict == "unverified"
    assert fr.integrity and "public.tokens" in fr.integrity
    assert any(f.code == "twin-integrity" for f in fr.findings)
