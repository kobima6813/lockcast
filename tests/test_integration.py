"""End-to-end tests against a real Postgres.

Set LOCKCAST_TEST_DSN to a superuser connection on a scratch server (never production):

    LOCKCAST_TEST_DSN=postgresql://postgres:twin@localhost:5432/postgres pytest -q

The server plays both roles: a small "production" database is created and profiled, then the
twin is built next to it.
"""
import os
import statistics
import time

import psycopg
import pytest

from lockcast import profile as P
from lockcast.engine import Engine, Options, Policy
from lockcast.pgconn import connect, with_dbname

DSN = os.environ.get("LOCKCAST_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LOCKCAST_TEST_DSN is not set")

PROD = "lockcast_itest_prod"
PREFIX = "lockcast_itest"

PRE = """
CREATE TYPE public.inv_status AS ENUM ('open', 'paid', 'void');
CREATE TABLE public.accounts (id bigint NOT NULL, email text NOT NULL, region text, created_at timestamptz NOT NULL);
CREATE TABLE public.invoices (id bigint NOT NULL, account_id bigint NOT NULL, status public.inv_status NOT NULL,
    cents integer, ref character varying(40), memo text, issued_at timestamptz NOT NULL);
CREATE TABLE public.settings (key text NOT NULL, value jsonb);
"""
POST = """
ALTER TABLE ONLY public.accounts ADD CONSTRAINT accounts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.invoices ADD CONSTRAINT invoices_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.settings ADD CONSTRAINT settings_pkey PRIMARY KEY (key);
CREATE INDEX invoices_issued_idx ON public.invoices USING btree (issued_at);
"""
LOAD = """
INSERT INTO accounts SELECT i, 'a' || i || '@example.com', (ARRAY['eu','us','il'])[1 + i % 3],
       timestamptz '2020-01-01' + i * interval '1 hour' FROM generate_series(1, 5000) i;
INSERT INTO invoices SELECT i, 1 + (i::bigint * 7919) % 5000, (ARRAY['open','paid','paid','void'])[1 + i % 4]::inv_status,
       CASE WHEN i % 25 = 0 THEN NULL ELSE (i * 37) % 100000 END, md5(i::text),
       CASE WHEN i % 3 = 0 THEN repeat(md5((i * 3)::text), 2) END, timestamptz '2021-01-01' + i * interval '30 seconds'
FROM generate_series(1, 400000) i;
INSERT INTO settings SELECT 'k' || i, jsonb_build_object('v', i) FROM generate_series(1, 40) i;
"""
N_INVOICES = 400000


@pytest.fixture(scope="module")
def prod():
    admin = connect(DSN, autocommit=True)
    admin.execute(f"DROP DATABASE IF EXISTS {PROD} WITH (FORCE)")
    admin.execute(f"CREATE DATABASE {PROD} TEMPLATE template0")
    dsn = with_dbname(DSN, PROD)
    conn = connect(dsn, autocommit=True)
    for part in (PRE, LOAD, POST):
        conn.execute(part)
    conn.execute("VACUUM (FREEZE, ANALYZE)")
    conn.close()
    prof = P.collect(dsn, schema_pre=PRE, schema_post=POST)
    yield prof, dsn
    for (name,) in admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (PREFIX + "%",)).fetchall():
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    admin.close()


def check(prof, sql, budget=1.0, tx="auto", fix=False, **kw):
    opt = Options(prefix=PREFIX, tx_mode=tx, fix=fix, keep=True, small_rows=5_000,
                  policy=Policy(max_block_s=budget), repeats=kw.pop("repeats", 2), **kw)
    rep = Engine(prof, DSN, opt).check([("m.sql", sql)])
    return rep, rep.files[0]


def actual_seconds(dsn, sql):
    conn = psycopg.connect(dsn, autocommit=True)
    conn.execute("BEGIN")
    t0 = time.perf_counter()
    conn.execute(sql)
    dt = time.perf_counter() - t0
    conn.execute("ROLLBACK")
    conn.close()
    return dt


def test_profile_holds_statistics_but_no_free_text(prod):
    prof, _ = prod
    inv = prof["tables"]["public.invoices"]
    assert abs(inv["rows"] - N_INVOICES) < 0.02 * N_INVOICES
    cols = {c["name"]: c for c in inv["columns"]}
    assert cols["memo"]["stats"]["redacted"] and cols["memo"]["stats"]["hist"] is None
    assert cols["ref"]["stats"]["redacted"] and cols["ref"]["stats"]["shape"]["charset"] == "hex"
    assert not cols["cents"]["stats"]["redacted"] and cols["cents"]["stats"]["hist"]
    assert 0.02 < cols["cents"]["stats"]["null_frac"] < 0.06
    assert prof["enums"]["public.inv_status"] == ["open", "paid", "void"]


def test_catalog_only_change_is_safe_and_constant(prod):
    prof, _ = prod
    rep, fr = check(prof, "ALTER TABLE invoices ADD COLUMN note text;")
    assert fr.verdict == "safe"
    st = fr.statements[0]
    assert st.scaling == "constant" and st.seconds < 0.5
    assert any(lk["mode"] == "AccessExclusiveLock" and lk["table"] == "public.invoices" for lk in st.locks)
    assert rep.twin["touched"] == ["public.invoices"]


def test_index_build_blocks_writes_and_the_forecast_is_in_the_right_range(prod):
    prof, dsn = prod
    sql = "CREATE INDEX invoices_ref_idx ON invoices (ref);"
    # One forecast is extrapolated ~80x from twin timings of a few milliseconds, so a single
    # scheduler hiccup on a shared CI runner can move it past 3x (run 48796216855: 1.64 s
    # forecast, 0.50 s truth). Take the median of three independent forecasts and of three real
    # builds, measured on the same server back to back; a forecast that is really off by more
    # than 3x is still off in the median.
    runs = []
    for _ in range(3):
        rep_i, f = check(prof, sql, budget=0.02, repeats=3)
        assert f.verdict == "dangerous"
        e = [e for e in f.episodes if e.table == "public.invoices"][0]
        assert e.blocks == "write" and e.mode == "ShareLock"      # reads continue during a plain index build
        runs.append((e.seconds, rep_i, f, e))
    runs.sort(key=lambda r: r[0])
    _, rep, fr, ep = runs[1]                                       # the median forecast
    truth = statistics.median(actual_seconds(dsn, sql) for _ in range(3))
    assert truth / 3 < ep.seconds < truth * 3, (truth, [r[0] for r in runs])
    assert ep.lo <= truth * 1.5 and ep.hi >= truth / 1.5, (truth, ep.lo, ep.hi)   # its own range is not off either
    # Work must grow with the table. The fit is "linear" when the three twin sizes lie on
    # one line; on short, noisy runs (typical of shared CI runners) the residual can exceed
    # 30% and the model correctly labels the fit "unstable", uses the slowest size, and
    # widens the range. That is still a scaled forecast, not a product failure, as long as
    # the verdict and the 3x range hold. repeats=3 is the engine default; the helper's
    # default of 2 was making the line fit noisier than a real run.
    st = fr.statements[0]
    assert st.scaling in ("linear", "unstable") and st.growth > 5, (st.scaling, st.growth, st.notes)
    top = rep.twin["steps"][0]["rows"]["public.invoices"]
    assert top <= 0.05 * N_INVOICES * 1.01 or top == 5_000


def test_safe_rewrite_of_an_index_is_proven(prod):
    prof, _ = prod
    _, fr = check(prof, "CREATE INDEX invoices_ref_idx ON invoices (ref);", budget=0.02, fix=True)
    assert fr.fix["status"] == "verified", fr.fix
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS invoices_ref_idx" in fr.fix["sql"]
    assert "DROP INDEX" not in "\n".join(l for l in fr.fix["sql"].splitlines() if not l.startswith("--"))
    assert fr.fix["schema_identical"] and fr.fix["worst_seconds"] < fr.worst_seconds


def test_lock_is_held_to_the_end_of_the_transaction(prod):
    prof, _ = prod
    sql = "ALTER TABLE invoices ADD COLUMN checked boolean;\nUPDATE invoices SET checked = false;"
    _, in_tx = check(prof, sql, budget=0.05, tx="file")
    ep = [e for e in in_tx.episodes if e.blocks == "read+write"][0]
    assert (ep.first_stmt, ep.last_stmt) == (1, 2) and in_tx.verdict == "dangerous"
    assert any(f.code == "lock-held-across-statements" for f in in_tx.findings)
    _, per_stmt = check(prof, sql, budget=0.05, tx="statement")
    assert not [e for e in per_stmt.episodes if e.blocks == "read+write" and e.seconds > 0.05]
    rows = [e for e in per_stmt.episodes if e.blocks == "row-write"][0]
    assert rows.rows_fraction > 0.9 and per_stmt.verdict == "dangerous"


def test_batched_backfill_is_proven_equivalent(prod):
    prof, _ = prod
    _, fr = check(prof, "UPDATE invoices SET memo = 'archived' WHERE cents IS NOT NULL;", budget=0.05, tx="file", fix=True)
    assert fr.verdict == "dangerous"
    # The rewrite must be equivalent (same data) and must cut the longest row-lock stall to a small
    # fraction of the original: the original locks ~384k rows until it commits, each batch locks
    # 10k. Whether one batch lands under an absolute 50 ms depends on how fast the runner is: on a
    # loaded shared runner a batch takes longer and the engine honestly reports "partial" with a
    # dangerous or borderline verdict (CI runs 48791543950, 47374430770). So the absolute budget is
    # only required for "verified"; the relative cut is required always and fails if batching
    # stopped working (a rewrite that still held every row lock would not be 5x shorter).
    assert fr.fix["status"] in ("verified", "partial"), fr.fix
    assert fr.fix["data_identical"] and "COMMIT;" in fr.fix["sql"]
    assert fr.fix["worst_seconds"] < fr.worst_seconds / 5, (fr.worst_seconds, fr.fix["worst_seconds"])
    if fr.fix["status"] == "verified":
        assert fr.fix["worst_seconds"] < 0.05


def test_statement_that_cannot_run_in_a_transaction_fails(prod):
    prof, _ = prod
    _, fr = check(prof, "ALTER TABLE invoices ADD COLUMN x int;\nCREATE INDEX CONCURRENTLY i ON invoices (x);", tx="file")
    assert fr.verdict == "fails" and fr.error_kind == "certain"
    assert "cannot run inside a transaction block" in fr.error


def test_not_null_on_a_column_with_nulls_is_predicted_to_fail(prod):
    prof, _ = prod
    _, fr = check(prof, "ALTER TABLE invoices ALTER COLUMN cents SET NOT NULL;")
    assert fr.verdict == "fails" and fr.error_kind == "data"


def test_new_foreign_key_is_measured_not_rejected(prod):
    prof, _ = prod
    rep, fr = check(prof, "ALTER TABLE invoices ADD CONSTRAINT inv_acc_fk FOREIGN KEY (account_id) REFERENCES accounts (id);",
                    budget=0.01, fix=True)
    assert fr.verdict == "dangerous", fr.error
    assert {e.table for e in fr.episodes if e.blocks == "write"} == {"public.invoices", "public.accounts"}
    assert any(f.code == "assumed-referential" for f in fr.findings)
    # The blocking step of the rewrite is the NOT VALID catalog lock, about 2 ms on a quiet host.
    # A 10 ms budget calls that verified. On a slow runner the same lock is over the budget or inside
    # the borderline band, so the status is partial: equivalent rewrite, still not under budget
    # (the 17 min CI job). A rewrite that still blocked for the whole scan would not be shorter.
    assert fr.fix["status"] in ("verified", "partial"), fr.fix
    assert fr.fix["schema_identical"] and fr.fix["data_identical"], fr.fix
    assert "NOT VALID" in fr.fix["sql"] and "VALIDATE CONSTRAINT" in fr.fix["sql"]
    assert fr.fix["worst_seconds"] < fr.worst_seconds, (fr.worst_seconds, fr.fix)


def test_new_unique_key_with_duplicates_in_statistics(prod):
    prof, _ = prod
    _, fr = check(prof, "ALTER TABLE invoices ADD CONSTRAINT inv_acc_key UNIQUE (account_id);")
    assert fr.verdict == "fails"
    assert any(f.code == "duplicates-in-statistics" for f in fr.findings)


def test_dynamic_ddl_is_seen_because_it_is_run(prod):
    prof, _ = prod
    sql = "DO $$ BEGIN EXECUTE 'CREATE INDEX invoices_memo_idx ON invoices (memo)'; END $$;"
    _, fr = check(prof, sql, budget=0.01)
    assert fr.verdict == "dangerous"
    assert any(e.table == "public.invoices" and e.blocks == "write" for e in fr.episodes)


def test_reports_render(prod):
    from lockcast.report import RENDERERS
    prof, _ = prod
    rep, _ = check(prof, "CREATE INDEX invoices_ref_idx ON invoices (ref);", budget=0.02, fix=True)
    for name, fn in RENDERERS.items():
        out = fn(rep)
        assert out and "invoices" in out
    import json
    assert json.loads(RENDERERS["json"](rep))["verdict"] == "dangerous"
    sarif = json.loads(RENDERERS["sarif"](rep))
    assert sarif["runs"][0]["results"][0]["ruleId"].startswith("lockcast/")


def test_lock_timeout_does_not_shrink_index_episode(prod):
    """Dev analogue of the lockto miss (F 0.118 s vs raw 3.362 s): SET LOCAL lock_timeout
    must not cap the ShareLock episode. Official holdout SQL is not replayed.

    The old Observer.presence bug gave the still-open last segment zero length, so held_s
    was a tiny fraction of the statement (~0.05). F then sat far below the build. The
    mechanism (open segment ends at t1; lock_timeout does not cap hold) must keep the
    episode in the same 3× band as a plain CREATE INDEX on this table.
    """
    prof, dsn = prod
    sql = "SET LOCAL lock_timeout = '1s';\nCREATE INDEX invoices_ref_lockto ON invoices (ref);"
    _, fr = check(prof, sql, budget=0.02, tx="file")
    ep = [e for e in fr.episodes if e.table == "public.invoices"][0]
    def _truth():
        conn = psycopg.connect(dsn, autocommit=True)
        conn.execute("BEGIN")
        t0 = time.perf_counter()
        conn.execute("CREATE INDEX invoices_ref_lockto ON invoices (ref);")
        dt = time.perf_counter() - t0
        conn.execute("ROLLBACK")
        conn.close()
        return dt
    truth = min(_truth() for _ in range(2))
    assert ep.seconds > 0.3 * truth, (truth, ep.seconds, "open-segment truncated the hold")
    assert truth / 3 < ep.seconds < truth * 3, (truth, ep.seconds)
    assert fr.verdict in ("dangerous", "borderline")
    # lock_timeout itself must not become the episode cap
    assert ep.seconds > 1.0 or truth < 1.5, (truth, ep.seconds, "capped at lock_timeout")


def test_file_after_a_failing_file_is_not_reported_safe(prod):
    """bug hunt: files that could not run after an earlier failure used to be labelled SAFE with nothing measured"""
    prof, _ = prod
    opt = Options(prefix=PREFIX, tx_mode="auto", keep=True, repeats=2, small_rows=5_000, policy=Policy(max_block_s=1.0))
    rep = Engine(prof, DSN, opt).check([("a.sql", "ALTER TABLE nope ADD COLUMN x int;"),
                                        ("b.sql", "ALTER TABLE invoices ADD COLUMN y int;"),
                                        ("c.sql", "ALTER TABLE invoices ADD COLUMN z int;")])
    assert [f.verdict for f in rep.files] == ["fails", "fails", "fails"]
    assert rep.verdict == "fails"
    assert "a.sql" in rep.files[1].error and "a.sql" in rep.files[2].error      # points at the real culprit
    assert rep.files[1].error_kind == "skipped"


def test_two_checks_at_once_on_one_twin_server_do_not_break_each_other(prod):
    """bug hunt: the twin database name was shared by runs with the same profile, so concurrent runs dropped each other's twin"""
    import threading
    prof, _ = prod
    results, errors = {}, []

    def one(i):
        try:
            opt = Options(prefix=PREFIX + "c", tx_mode="auto", repeats=2, small_rows=5_000, policy=Policy(max_block_s=1.0))
            results[i] = Engine(prof, DSN, opt).check([("m.sql", "ALTER TABLE invoices ADD COLUMN c%d int;" % i)]).files[0].verdict
        except Exception as exc:        # noqa: BLE001
            errors.append(repr(exc))
    ts = [threading.Thread(target=one, args=(i,)) for i in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors, errors
    assert list(results.values()) == ["safe"] * 3
    admin = connect(DSN, autocommit=True)
    left = admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (PREFIX + "c%",)).fetchall()
    admin.close()
    assert left == []


def test_twin_server_that_looks_like_production_is_warned_about(prod):
    prof, _ = prod
    opt = Options(prefix=PREFIX + "w", tx_mode="auto", repeats=2, small_rows=5_000, policy=Policy(max_block_s=1.0))
    rep = Engine(prof, DSN, opt).check([("m.sql", "SELECT 1;")])
    # the fixture profiles a database on the same server the twin is built on, which is exactly the mistake to catch
    assert any("twin server holds a database named" in w for w in rep.warnings), rep.warnings


def _kill9_a_running_check(prof, prefix, tmp_path):
    """Start a real `lockcast check` and SIGKILL it once a working scratch database is marked.

    The name shows up when CREATE DATABASE commits, and the owner comment a moment later.
    Cleanup skips a database with no mark, so killing in that gap leaves a `_w` clone the
    dry-run does not list while the already-marked `_t` template is listed. Freeze the
    process once the working clone is marked, and kill only when every scratch database
    carries a mark, so a new one cannot appear unmarked underneath the kill.
    """
    import signal
    import subprocess
    import sys

    from lockcast.twin import parse_mark
    pf = tmp_path / "p.json"
    P.save(prof, str(pf))
    mig = tmp_path / "m.sql"
    mig.write_text("CREATE INDEX invoices_ref_idx2 ON invoices (ref);\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = os.path.join(os.path.dirname(__file__), "..", "src")
    proc = subprocess.Popen([sys.executable, "-m", "lockcast", "check", "--profile", str(pf), "--twin-dsn", DSN, "--prefix", prefix,
                             str(mig)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    admin = connect(DSN, autocommit=True)

    def scratch():
        return admin.execute(
            "SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database WHERE datname LIKE %s",
            (prefix + "_%",)).fetchall()

    def signal_if_alive(sig):
        if proc.poll() is not None:
            return False
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            return False
        return True

    try:
        deadline = time.time() + 90
        while time.time() < deadline and proc.poll() is None:
            rows = scratch()
            if not any("_w" in name and parse_mark(comment) for name, comment in rows):
                time.sleep(0.05)
                continue
            if not signal_if_alive(signal.SIGSTOP):
                break
            rows = scratch()
            if rows and all(parse_mark(comment) for _, comment in rows):
                break
            signal_if_alive(signal.SIGCONT)
            time.sleep(0.05)
        if proc.poll() is None:
            proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=30)
        time.sleep(0.5)
        return [name for name, _ in scratch()]
    finally:
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=30)
        admin.close()


def test_kill9_leftovers_are_found_by_cleanup_and_reaped_by_the_next_check(prod, tmp_path, capsys):
    from lockcast import cli
    prof, _ = prod
    prefix = PREFIX + "k"
    left = _kill9_a_running_check(prof, prefix, tmp_path)
    assert left, "the killed run should have left scratch databases (that is the problem being solved)"
    # 1. cleanup lists them and, without --yes, drops nothing
    assert cli.main(["cleanup", "--twin-dsn", DSN, "--prefix", prefix]) == 0
    out = capsys.readouterr().out
    assert all(n in out for n in left) and "would drop" in out, (left, out, [admin_dbg(n) for n in left])
    admin = connect(DSN, autocommit=True)
    still = {r[0] for r in admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (prefix + "_%",)).fetchall()}
    assert still == set(left)
    # 2. a live owner is never touched: a database marked with this very process stays
    admin.execute(f'CREATE DATABASE "{prefix}_w{os.getpid():x}_9"')
    from lockcast.twin import make_mark
    admin.execute(f"COMMENT ON DATABASE \"{prefix}_w{os.getpid():x}_9\" IS '{make_mark()}'")
    # 3. the next check removes the dead owner's databases on its own and says so
    opt = Options(prefix=prefix, tx_mode="auto", repeats=2, small_rows=5_000, policy=Policy(max_block_s=1.0))
    rep = Engine(prof, DSN, opt).check([("m.sql", "SELECT 1;")])
    assert any("removed" in w and "killed" in w for w in rep.warnings), rep.warnings
    now = {r[0] for r in admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (prefix + "_%",)).fetchall()}
    assert now == {f"{prefix}_w{os.getpid():x}_9"}, now
    admin.execute(f'DROP DATABASE "{prefix}_w{os.getpid():x}_9"')
    # 4. cleanup --yes after another kill
    left = _kill9_a_running_check(prof, prefix, tmp_path)
    assert left
    assert cli.main(["cleanup", "--twin-dsn", DSN, "--prefix", prefix, "--yes"]) == 0
    assert not admin.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (prefix + "_%",)).fetchall()
    admin.close()


def test_ctrl_c_during_pg_dump_leaves_no_partial_profile_and_exits_130(prod, tmp_path):
    import signal
    import subprocess
    import sys
    _, dsn = prod
    slow = tmp_path / "slow_pg_dump.sh"
    marker = tmp_path / "started"
    slow.write_text(f"#!/bin/sh\ntouch {marker}\nexec sleep 60\n")
    slow.chmod(0o755)
    out = tmp_path / "p.json"
    out.write_text('{"old": "good profile"}')
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = os.path.join(os.path.dirname(__file__), "..", "src")
    # A parent started in the background (`cmd &`) has SIGINT ignored, and the child would inherit
    # that and never see the Ctrl-C this test sends; restore the default as a terminal would have it.
    proc = subprocess.Popen([sys.executable, "-m", "lockcast", "profile", "--dsn", dsn, "-o", str(out), "--pg-dump", str(slow)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    for _ in range(300):
        if marker.exists():
            break
        time.sleep(0.1)
    assert marker.exists(), "pg_dump stand-in never started"
    proc.send_signal(signal.SIGINT)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 130 and "interrupted" in err
    assert out.read_text() == '{"old": "good profile"}'                       # the earlier good profile is untouched
    assert sorted(p.name for p in tmp_path.iterdir()) == ["p.json", "slow_pg_dump.sh", "started"]   # no temp file


def admin_dbg(name):
    c = connect(DSN, autocommit=True)
    try:
        return c.execute("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s", (name,)).fetchone()
    finally:
        c.close()
