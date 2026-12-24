"""The check pipeline: seed run, twin sizing, ladder runs, forecast, verdict."""
from __future__ import annotations

import math
import re
import time
from dataclasses import asdict, dataclass, field

import psycopg
from pglast import ast
from pglast.visitors import Visitor

from . import __version__
from .model import (Episode, Ladder, StmtForecast, attach_queue_forecast, build_episodes, forecast_statements,
                    parse_timeout_ms, pretty_mode)
from .pgconn import is_connection_loss, connect, fetchall
from .runner import MigrationRunner, RunResult, resolve_tx_mode
from .sqlsplit import Statement, declared_tx_mode, split_statements
from .clock import CLOCK
from .safety import Risk
from .twin import TwinBuilder, TwinPlan, plan_twin, seed_rows, session_settings

DATA_ERRORS = ("22", "23")      # data exception, integrity constraint violation


@dataclass
class Policy:
    max_block_s: float | None = None         # explicit wall-clock cap in production seconds; None = traffic rule
    max_read_block_s: float | None = None    # override for stalls that block reads
    max_write_block_s: float | None = None   # override for stalls that block writes only
    rowlock_fraction: float = 0.10           # retained for callers; not used as a danger cutoff (see GATES §5)
    per_table: dict[str, float] = field(default_factory=dict)
    strict: bool = False                     # judge by the upper end of the forecast range
    include_queue: bool = True               # add the forecast lock-queue wait (p90) when workload samples exist
    wal_warn_bytes: int = 1 << 30
    profile: dict | None = None              # used for traffic-relative budgets
    blocked_query_budget: float = 100.0

    def budget_for(self, ep: Episode) -> float:
        if ep.table in self.per_table:
            return self.per_table[ep.table]
        if "read" in ep.blocks and self.max_read_block_s is not None:
            return self.max_read_block_s
        if "read" not in ep.blocks and self.max_write_block_s is not None:
            return self.max_write_block_s
        if self.max_block_s is not None:
            return self.max_block_s
        from .policy import budget_seconds
        return budget_seconds(self.profile, ep.table, ep.blocks)


@dataclass
class Options:
    budget_fraction: float = 0.02          # v10: was 0.05 (A5 twin cost); full-size rehearsals keep their own budget
    max_twin_bytes: int = 2 << 30
    small_rows: int = 50_000
    ladder: int = 3
    repeats: int = 3
    tx_mode: str = "auto"                    # auto | file | statement
    speed_factor: float | None = None          # None = compare host benchmarks; else production seconds per twin-host second
    io_aware: bool = True                    # add production's observed block-read latency for big tables
    prefix: str = "lockcast"
    keep: bool = False
    fix: bool = True
    manage_server: bool = True
    policy: Policy = field(default_factory=Policy)
    probe_dsn: str | None = None             # v8: read-only work-equivalent probes on production (see probe.py)
    probe_all: bool = False                  # v8 (tune build costs): probe regardless of the near-budget band
    full_all: bool = False                   # v9 (dev data only): full-size rehearsal regardless of the band
    pace: bool = True                        # v10.2: pace probe around every timed twin run (pace.py)
    use_m2: bool = True                      # v0.10.5: key-only identity for CREATE INDEX forecasts
    m2_max_growth: float = 10.0              # v0.10.6 (F3): M2 replaces the ladder only up to this production/twin row growth
    max_rehearsal_bytes: int = 4 << 30       # v0.10.6 (F2): full-size rehearsal budget is sized by the touched tables, up to this
    integrity_min: float = 0.98              # v0.10.6 (F1): requested twin rows below this share -> verdict unverified
    raw_sql: bool = False                     # disable migration runner conventions on direct input
    strict_updates: bool = False              # keep the conservative developer UPDATE policy


@dataclass
class Unit:
    path: str
    sql: str
    statements: list[Statement]
    tx_mode: str


@dataclass
class Finding:
    level: str            # "danger" | "warn" | "info"
    code: str
    message: str
    line: int = 0
    table: str = ""


@dataclass
class FileReport:
    path: str
    tx_mode: str
    verdict: str                               # safe | borderline | unverified | dangerous | fails
    statements: list[StmtForecast]
    episodes: list[Episode]
    findings: list[Finding]
    worst_seconds: float = 0.0
    total_seconds: float = 0.0
    twin_seconds: float = 0.0
    wal_bytes: float = 0.0
    error: str | None = None
    error_kind: str | None = None              # "certain" | "data"
    fix: dict | None = None
    verdict_strict: str | None = None          # v0.10.6 (F4): verdict judged by the upper end of every range (secondary)
    integrity: dict | None = None              # v0.10.6 (F1): {table: [got, wanted]} for twin tables below integrity_min
    lock_verdict: str | None = None           # result before the independent safety review
    risks: list[Risk] = field(default_factory=list)
    alternative: dict | None = None          # different intent, separate from a verified lock rewrite


@dataclass
class CheckReport:
    version: str
    files: list[FileReport]
    verdict: str
    twin: dict
    profile: dict
    warnings: list[str]
    elapsed_s: float
    policy: dict
    clock: str = CLOCK                       # v0.10.5: forecast and truth are raw host seconds
    speed_factor: float | None = None        # production seconds per twin-host second; ~1 when they share a host
    verdict_strict: str | None = None        # v0.10.6 (F4): secondary verdict judged by the upper end of every range

    def to_dict(self) -> dict:
        return asdict(self)


def make_units(files: list[tuple[str, str]], tx_mode: str, *, raw: bool = False) -> list[Unit]:
    units = []
    for path, sql in files:
        sts = split_statements(sql, raw=raw)
        units.append(Unit(path=path, sql=sql, statements=sts,
                          tx_mode=resolve_tx_mode(sts, tx_mode, None if raw else declared_tx_mode(sql))))
    return units


def _discovery_targets(units: list[Unit], results: list[RunResult]) -> set[str]:
    """Direct agent targets plus relations accessed indirectly, e.g. by a trigger."""
    targets: set[str] = set()

    class References(Visitor):
        def visit_RangeVar(self, ancestors, node):
            targets.add(f"{node.schemaname or 'public'}.{node.relname}")

    def add_name(parts):
        targets.add(f"{parts[-2].sval if len(parts) > 1 else 'public'}.{parts[-1].sval}")

    # Locks can be missed for very short autocommitted commands. DROP and
    # COMMENT store the table name as a list of identifiers, not a RangeVar.
    for unit in units:
        for st in unit.statements:
            node = st.node
            if isinstance(node, ast.DropStmt) and node.removeType.name == "OBJECT_TABLE":
                for name in node.objects:
                    add_name(name)
            elif isinstance(node, ast.CommentStmt):
                if node.objtype.name == "OBJECT_TABLE":
                    add_name(node.object)
                elif node.objtype.name in ("OBJECT_COLUMN", "OBJECT_TABCONSTRAINT"):
                    add_name(node.object[:-1])
            elif node is not None:
                References()(node)
    for res in results:
        for r in res.stmts:
            targets.update(lo.table for lo in r.locks)
            targets.update(r.tuples)
            targets.update(r.dropped)
            targets.update(r.rewrote)
    return targets


class Engine:
    def __init__(self, profile: dict, twin_dsn: str, options: Options | None = None, log=None):
        self.profile = profile
        self.opt = options or Options()
        self.opt.policy.profile = profile
        self.log = log or (lambda *_: None)
        self.twin_dsn = twin_dsn
        self.builder = TwinBuilder(profile, twin_dsn, prefix=self.opt.prefix, log=self.log)
        self.builder.shared_names = bool(self.opt.keep)      # kept twins keep a stable name so the next run can reuse them
        self.warnings: list[str] = []
        if self.opt.speed_factor is None:
            try:
                from .policy import speed_factor as _sf
                # v5: one cold probe could be 2x off under transient load (v4/v5 dev runs: implied factor
                # 0.5-1.1 on the same host). Best of 5 per probe = the host's unloaded speed.
                from .hostbench import run_probes_robust
                key = ("robust", twin_dsn)
                from . import hostbench as _hb
                if key not in _hb._CACHE:
                    # Twin is a scratch server: full probes (CPU + pg_temp seq/upd). Production profile is CPU-only
                    # unless --temp-table-probes; speed_factor uses the probes both sides measured.
                    _hb._CACHE[key] = run_probes_robust(twin_dsn, rounds=3, repeats=5, temp_tables=True)
                bench = _hb._CACHE[key]
                self.opt.speed_factor = _sf(profile.get("host_benchmark"), bench)
                self.log(f"host-speed factor {self.opt.speed_factor:.3f} (production seconds per twin-host second)")
                if self.opt.probe_dsn:
                    # v10: the profile's benchmark can be hours old (v9: profile on a slow evening, checks next morning,
                    # factor 1.17 from two ~10 ms probes). With a read-only production DSN, measure now: the same
                    # read-only CPU query, interleaved on production and twin, best of 5 each.
                    k2 = ("cpu-now", self.opt.probe_dsn, twin_dsn)
                    if k2 not in _hb._CACHE:
                        _hb._CACHE[k2] = _hb.cpu_ratio_now(self.opt.probe_dsn, twin_dsn)
                    now = _hb._CACHE[k2]
                    if now:
                        from .policy import speed_note
                        note = speed_note(self.opt.speed_factor, now)
                        if note:
                            self.warnings.append(note)
                        self.opt.speed_factor = now
                        self.log(f"host-speed factor measured now (read-only CPU probe): {now:.3f}")
            except Exception as exc:
                self.opt.speed_factor = 1.0
                self.log(f"host-speed benchmark skipped ({exc}); using speed_factor=1.0")
        self.intent_notes: list[dict] = []
        self.prod_rows = {k: float(max(t["rows"], 0)) for k, t in profile["tables"].items()}
        self.known = set(profile["tables"])
        self._clone_n = 0
        self._seed = None
        self._twin_read_us: list[float] = []
        self._pacer = None
        self.pace_kept: list[dict] = []           # runs kept although the host stayed off pace (v10.2)

    def pacer(self):
        if not self.opt.pace:
            return None
        if self._pacer is None:
            from . import pace as _pace
            from .pgconn import connect as _connect
            probe = _pace.make_probe(self.builder.db_dsn, _connect)
            self._pacer = _pace.Pacer(probe, _pace.store_path(self.twin_dsn))
            self._pacer.warm(5)
        return self._pacer

    def adopt_intent(self, statement_lists) -> None:
        """Generate twin rows that satisfy the keys the migration is about to declare."""
        from .intent import apply as apply_intent
        synth_profile, notes = apply_intent(self.profile, statement_lists)
        self.intent_notes = notes
        before = self.builder.fingerprint()
        self.builder.profile = synth_profile
        self.builder._fingerprint = None
        if self.builder.fingerprint() != before:
            # different rows are needed: twins built so far stay on the server but are not reused
            self.builder.cache = {}
            self._seed = None

    # ---- running -------------------------------------------------------------------

    def _run_units(self, template: str, units: list[Unit], settings: list[str], after=None,
                   observe: bool = True, paced: bool = True) -> list[RunResult]:
        pc = self.pacer() if paced else None
        if pc is None:
            return self._run_units_once(template, units, settings, after, observe)
        res, bad = pc.run(lambda: self._run_units_once(template, units, settings, after, observe), what=template)
        if bad:
            self.pace_kept.append({"twin": template, "off": bad})
            self.log(f"twin host off pace after back-off ({bad}); run kept and flagged")
        return res

    def _run_units_once(self, template: str, units: list[Unit], settings: list[str], after=None,
                        observe: bool = True) -> list[RunResult]:
        self._clone_n += 1
        name = f"{self.opt.prefix}_w{self.builder._owner}_{self._clone_n}"
        self.builder.clone(template, name)
        self.builder.settle()
        dsn = self.builder.db_dsn(name)
        results: list[RunResult] = []
        try:
            failed = False
            for u in units:
                if failed:
                    # a later file cannot be judged once an earlier one failed
                    results.append(RunResult(stmts=[], groups=[], failed=True, seconds=0.0))
                    continue
                res = MigrationRunner(dsn, settings=settings, observe=observe).run(u.statements, u.tx_mode)
                results.append(res)
                failed = res.failed
            if self.opt.raw_sql and self._seed and self._seed.warnings:
                # Re-evaluate on every clone. A later run or a proposed
                # alternative may touch more tables than the dry run did.
                notes = self._seed.discovery_warnings(self.builder.profile, _discovery_targets(units, results))
                self.warnings.extend(f"twin: {w}" for w in notes if f"twin: {w}" not in self.warnings)
            if after is not None:
                after(dsn, results)
            self._note_read_latency(name)
        finally:
            try:
                self.builder.drop(name)
            except psycopg.Error:
                pass
        return results

    def _note_read_latency(self, dbname: str) -> None:
        """Time per block read the twin server showed during this run (its cache is always warm)."""
        try:
            time.sleep(0.02)
            row = fetchall(self.builder.admin(), "SELECT blks_read, blk_read_time FROM pg_stat_database WHERE datname = %s",
                           (dbname,))
            if row and row[0][0] and row[0][0] > 2000 and row[0][1]:
                self._twin_read_us.append(float(row[0][1]) * 1000.0 / float(row[0][0]))
        except psycopg.Error:
            pass

    def io_model(self) -> dict | None:
        """Extra read time per block production pays over the twin, for tables too big for shared buffers."""
        io = self.profile.get("io") or {}
        prod_us = io.get("bulk_us_per_block") or io.get("all_us_per_block")
        if not prod_us or io.get("track_io_timing") != "on":
            return None
        twin_us = sorted(self._twin_read_us)[len(self._twin_read_us) // 2] if self._twin_read_us else 1.2
        from .profile import setting_bytes
        # A table is taken to be served from memory unless it is large against the cache:
        # bigger than shared_buffers, or than a quarter of effective_cache_size.
        big = max(setting_bytes(self.profile, "shared_buffers", 128 << 20),
                  setting_bytes(self.profile, "effective_cache_size", 4 << 30) // 4)
        return {"prod_us": prod_us, "twin_us": twin_us, "extra_us": max(prod_us - twin_us, 0.0),
                "big_bytes": big,
                "source": "pg_stat_io bulkread" if io.get("bulk_us_per_block") else "pg_stat_database"}

    def seed(self):
        if self._seed is None:
            ready = self.builder.is_built(seed_rows(self.profile))
            self.log("seed twin (every table, a few rows): " + ("cached" if ready else "building"))
            self._seed = self.builder.build(seed_rows(self.profile), "seed")
            if not self.opt.raw_sql:
                self.warnings.extend(f"twin: {w}" for w in self._seed.warnings)
        return self._seed

    def measure(self, units: list[Unit], after_top=None) -> dict:
        """Seed run, plan, ladder runs. Returns everything the forecast needs."""
        seed = self.seed()
        self.log("dry run on the seed twin to see which tables the migration touches")
        seed_runs = self._run_units(seed.dbname, units, session_settings(self.profile, 1.0, self.builder.version),
                                    paced=False)
        touched: set[str] = set()
        for res in seed_runs:
            for r in res.stmts:
                for lo in r.locks:
                    touched.add(lo.table)
                touched.update(r.tuples)
        touched &= self.known
        plan = plan_twin(self.profile, touched, self.opt.budget_fraction, self.opt.max_twin_bytes,
                         self.opt.small_rows, self.opt.ladder)
        ladder_rows: list[dict[str, int]] = []
        ladder_runs: list[list[list[RunResult]]] = []   # [step][repeat][unit]
        twins = []
        if any(res.failed for res in seed_runs) and not touched:
            plan.steps = []
        for k, rows in enumerate(plan.steps):
            ready = self.builder.is_built(rows)
            self.log(f"twin {k + 1}/{len(plan.steps)} ({'cached' if ready else 'building'}): " + ", ".join(
                f"{t.split('.', 1)[-1]}={n:,}" for t, n in sorted(rows.items(), key=lambda kv: -kv[1])[:4]))
            tw = self.builder.build(rows, f"s{k}")
            twins.append(tw)
            if k == 0:
                self.warnings.extend(f"twin: {w}" for w in tw.warnings if f"twin: {w}" not in self.warnings)
            fracs = [rows[t] / self.prod_rows[t] for t in plan.touched
                     if t in rows and self.prod_rows.get(t, 0) > rows[t]]
            settings = session_settings(self.profile, min(fracs) if fracs else 1.0, self.builder.version)
            reps = []
            n_rep = self.opt.repeats
            rep = 0
            while rep < n_rep:
                t0 = time.time()
                res = self._run_units(tw.dbname, units, settings, after=after_top if (k == 0 and rep == 0) else None)
                reps.append(res)
                took = time.time() - t0
                rep += 1
                if took > 30:                   # long runs are stable; do not repeat them
                    break
                if took > 10 and rep >= 2:
                    break
                if rep == n_rep and n_rep < self.opt.repeats + 2 and took < 5:
                    # short runs are noisy: if the repeats disagree by more than a quarter, take two more
                    tot = sorted(sum(s.seconds for r in rr for s in r.stmts) for rr in reps)
                    if tot[0] > 0.02 and tot[-1] > 1.25 * tot[0]:
                        n_rep += 2
            # v10: the first run on a freshly built twin pays cold-cache costs; when the repeats disagreed enough to
            # be extended and the first one is the slowest, it is dropped (integration test flaked on first runs)
            if len(reps) >= 3:
                tots = [sum(s.seconds for r in rr for s in r.stmts) for rr in reps]
                rest = sorted(tots[1:])
                if tots[0] == max(tots) and tots[0] > 1.25 * rest[len(rest) // 2]:
                    reps = reps[1:]
            ladder_rows.append(rows)
            ladder_runs.append(reps)
            if k == 0:
                settings0 = settings
        return {"seed_runs": seed_runs, "plan": plan, "rows": ladder_rows, "runs": ladder_runs, "twins": twins,
                "settings0": settings0 if plan.steps else None}

    # ---- v7 borderline resolution ------------------------------------------------------

    def _in_band(self, reports: list[FileReport], band: float, cfg: dict | None = None, rowwrite: bool = False) -> bool:
        pol = self.opt.policy
        for r in reports:
            if r.verdict == "fails":
                continue
            for ep in r.episodes:
                if ep.blocks == "row-write" and not rowwrite:
                    continue
                sts = [f for f in (getattr(r, "statements", None) or []) if ep.first_stmt <= f.index <= ep.last_stmt and f.seconds > 0]
                tot = sum(f.seconds for f in sts)
                if sts and all((f.probe or {}).get("exact") for f in sts if f.seconds >= 0.2 * tot):
                    continue                       # v10: exact (pg_sleep) episodes need no re-measurement
                budget = pol.budget_for(ep)
                if budget <= 0:
                    continue
                lo, hi = (float(cfg.get("band_lo", 0.4)), float(cfg.get("band_hi", 2.5))) if cfg else (band, 1.0 / band)
                if lo * budget <= ep.seconds < hi * budget:
                    return True
        return False

    # ---- v9 full-size rehearsal ----------------------------------------------------------

    def rehearse_full(self, units: list[Unit], m: dict, cfg: dict) -> int:
        """Near the budget line, stop extrapolating: build a synthetic twin in which every touched table has (nearly)
        production's row count, within the same twin budget (A5), and run the migration there ``reps`` times.
        Returns the number of runs (0 = not possible: a touched table is too big for the budget)."""
        plan: TwinPlan = m.get("plan")
        if not plan or not plan.steps or not plan.touched:
            return 0
        tables = self.profile["tables"]
        from .twin import EMPTY_DB_BYTES, _bytes_per_row
        top = dict(plan.steps[0])
        touched = [t for t in plan.touched if t in top and tables.get(t)]
        if not touched:
            return 0
        prod = {t: int(max(tables[t]["rows"], 0)) for t in touched}
        if all(top[t] >= prod[t] for t in touched):
            return 0                                   # the twin already holds every touched table whole
        other = EMPTY_DB_BYTES + sum(n * _bytes_per_row(tables[k]) for k, n in top.items() if k not in touched)
        full = sum(prod[t] * _bytes_per_row(tables[t]) for t in touched)
        # v0.10.6 (F2): the rehearsal budget follows the touched tables (what a full-size copy needs), not a share of
        # the whole database, so that the biggest tables, which are the dangerous ones, can be rehearsed; capped by
        # max_rehearsal_bytes. The v9 share of the database still applies when it is larger.
        share = float(cfg.get("budget_fraction", self.opt.budget_fraction)) * self.profile["database_bytes"]
        need = (other + full) * 1.1
        budget = min(max(share, need), float(self.opt.max_rehearsal_bytes)) * float(cfg.get("budget_margin", 0.95))
        f = min(1.0, (budget - other) / full) if full > 0 else 1.0
        if f < float(cfg.get("min_fraction", 0.5)):
            return 0
        rows = dict(top)
        for t in touched:
            rows[t] = max(top[t], int(prod[t] * f))
        t0 = time.time()
        self.log(f"full-size rehearsal twin ({f:.0%} of production rows): " + ", ".join(
            f"{t.split('.', 1)[-1]}={rows[t]:,}" for t in touched))
        tw = self.builder.build(rows, "full")
        settings = session_settings(self.profile, f, self.builder.version)
        reps, n = [], int(cfg.get("reps", 3))
        while len(reps) < n:
            reps.append(self._run_units(tw.dbname, units, settings))
            if len(reps) == n and n < int(cfg.get("max_reps", 7)):
                # adaptive repetition: keep going while the runs disagree by more than ``spread``
                tot = sorted(sum(s.seconds for r in rr for s in r.stmts) for rr in reps)
                if tot[0] > 0.02 and tot[-1] > (1 + float(cfg.get("spread", 0.15))) * tot[0]:
                    n += 2
        m["full"] = {"twin": tw, "rows": rows, "runs": reps, "tables": [t.split(".", 1)[-1] for t in touched], "fraction": f,
                     "touched": touched, "bytes": tw.bytes, "build_seconds": tw.seconds, "seconds": time.time() - t0,
                     "k": cfg.get("k") or {}, "sigma": float(cfg.get("sigma", 0.15))}
        return len(reps)

    def remeasure_full(self, units: list[Unit], m: dict, n: int) -> int:
        """v10 (b): a full-size forecast that still lands just under the line (0.7..1.0 x budget) gets ``n`` more full-size
        runs; the forecast is the median of all of them (false alarms near 1 s came from single noisy medians)."""
        full = m.get("full")
        if not full:
            return 0
        tw = self.builder.build(full["rows"], "full")
        settings = session_settings(self.profile, full["fraction"], self.builder.version)
        for _ in range(n):
            full["runs"].append(self._run_units(tw.dbname, units, settings))
        return n

    def _apply_full(self, ui: int, fcs, full: dict) -> None:
        """Replace forecasts of statements whose touched tables were all rehearsed at (nearly) full size."""
        runs = [rr[ui] for rr in full["runs"] if ui < len(rr)]
        if not runs or any(r.failed for r in runs):
            return
        rows = full["rows"]
        for fc in fcs:
            if fc.error:
                continue
            tbls = list((fc.tuples_prod or {}).keys())
            if any(t not in full["touched"] and self.prod_rows.get(t, 0) > rows.get(t, 0) for t in tbls):
                continue
            secs = sorted(st.seconds for r in runs for st in r.stmts if st.index == fc.index)
            if len(secs) < len(runs):
                continue
            from .model import _undisturbed
            secs = sorted(_undisturbed(secs))        # v10.1: drop runs an outside disturbance slowed (>4x spread)
            med = secs[len(secs) // 2] if len(secs) % 2 else 0.5 * (secs[len(secs) // 2 - 1] + secs[len(secs) // 2])
            g = 1.0
            if fc.scaling != "constant" and tbls:
                g = max(self.prod_rows.get(t, 0) / max(rows.get(t, 1), 1) for t in tbls)
                g = max(g, 1.0)
            cls = getattr(fc, "calib_class", None) or "_default"
            k = float((full.get("k") or {}).get(cls, (full.get("k") or {}).get("_default", 1.0)))
            new = med * g * k * (self.opt.speed_factor or 1.0)
            sig = float(full.get("sigma", 0.15))
            fc.probe = dict(fc.probe or {}, full={"median_s": med, "runs": secs, "growth": g, "k": k,
                                                  "twin_forecast_s": fc.seconds, "fraction": full["fraction"]})
            fc.notes.append(f"full-size rehearsal: {med:.2f} s at {full['fraction']:.0%} of production rows "
                            f"(median of {len(secs)}); forecast {new:.2f} s (extrapolated twin said {fc.seconds:.2f} s)")
            fc.seconds, fc.lo, fc.hi = new, new * math.exp(-1.645 * sig), new * math.exp(1.645 * sig)


    def _apply_m2(self, fcs, m: dict) -> None:
        """v0.10.5: replace CREATE INDEX point forecasts with the M2 key-only identity (raw host seconds)."""
        if not self.opt.use_m2 or not m.get("twins"):
            return
        try:
            from .idxsplit import apply_to_forecasts
            apply_to_forecasts(fcs, self.builder.db_dsn(m["twins"][0].dbname), m["twins"][0].rows, self.prod_rows,
                               self.opt.speed_factor or 1.0, m.get("settings0") or [], max_growth=self.opt.m2_max_growth)
        except Exception as exc:  # noqa: BLE001 — keep the ladder forecast; do not fail the check
            self.warnings.append(f"M2 index split skipped: {exc}")

    def remeasure(self, units: list[Unit], m: dict, extra: int = 3) -> int:
        """Re-run the largest twin ``extra`` more times; the forecast then uses the median of all its runs."""
        if not m.get("twins") or not m.get("runs") or m.get("settings0") is None:
            return 0
        tw = m["twins"][0]
        done = 0
        for _ in range(extra):
            m["runs"][0].append(self._run_units(tw.dbname, units, m["settings0"]))
            done += 1
        return done

    # ---- judging -------------------------------------------------------------------

    def judge(self, units: list[Unit], m: dict) -> list[FileReport]:
        pol = self.opt.policy
        reports = []
        for ui, u in enumerate(units):
            seed_res: RunResult = m["seed_runs"][ui]
            if u.statements and seed_res.failed and not seed_res.stmts:
                # an earlier file failed, so this one never ran: say so, do not report it as SAFE with nothing measured
                prev = next((r.path for r in reports if r.verdict == "fails" and r.error_kind != "skipped"), "an earlier file")
                msg = f"not checked: {prev} fails, so this file could not run after it. Fix {prev} and check again."
                reports.append(FileReport(path=u.path, tx_mode=u.tx_mode, verdict="fails", statements=[], episodes=[],
                                          findings=[Finding("danger", "fails", msg, 0)], error=msg, error_kind="skipped"))
                continue
            rows = m["rows"]
            runs = [[rep[ui] for rep in step] for step in m["runs"]]
            usable = [k for k in range(len(rows)) if runs[k] and any(r.stmts for r in runs[k])]
            if not usable:
                # only the seed run exists (the migration failed before touching anything)
                ladder = Ladder(rows=[seed_rows(self.profile)], runs=[[seed_res]])
            else:
                ladder = Ladder(rows=[rows[k] for k in usable], runs=[runs[k] for k in usable])
            big = {}
            io = self.io_model() if self.opt.io_aware else None
            io = dict(io or {})
            io["profile"] = self.profile
            if io.get("extra_us"):
                big = {k: t["heap_bytes"] + t["toast_bytes"] for k, t in self.profile["tables"].items()
                       if t["heap_bytes"] + t["toast_bytes"] > io["big_bytes"]}
            fcs = forecast_statements(u.statements, ladder, self.prod_rows, self.opt.speed_factor, io=io, big_tables=big)
            from .calib import apply as _calibrate
            _calibrate(fcs, self.profile)
            if m.get("full"):
                self._apply_full(ui, fcs, m["full"])
            _exact_sleep(fcs)
            self._apply_m2(fcs, m)
            if self.opt.probe_dsn:
                self._dup_probe(u, fcs)
            ref = ladder.runs[0][0]
            eps = build_episodes(fcs, ref.groups, self.prod_rows, self.known, pol.rowlock_fraction,
                                 self.profile.get("workload"))
            if self.opt.probe_dsn and self._probe_statements(ui, u, fcs, eps):
                eps = build_episodes(fcs, ref.groups, self.prod_rows, self.known, pol.rowlock_fraction,
                                 self.profile.get("workload"))
            attach_queue_forecast(eps, self.profile.get("workload"))
            from .a4band import expand_episodes
            expand_episodes(eps)
            rep = FileReport(path=u.path, tx_mode=u.tx_mode, verdict="safe", statements=fcs, episodes=eps, findings=[])
            self._findings(u, rep, seed_res, ladder)
            reports.append(rep)
        return reports

    # ---- v10 duplicate probe ---------------------------------------------------------------

    def _dup_probe(self, u: Unit, fcs) -> None:
        """UNIQUE index / constraint on a table production already holds: decide on production (read-only, bounded)
        whether the key has duplicates (dupprobe.py). Duplicates found -> the statement fails (23505 / 23502)."""
        from .dupprobe import DupProber, derive_unique
        from .probe import Prober
        from .calib import params as _cp
        cfg = ((_cp() or {}).get("dup")) or {}
        if cfg.get("off"):
            return
        if not hasattr(self, "_prober"):
            pb = ((_cp() or {}).get("probe")) or {}
            self._prober = Prober(self.opt.probe_dsn, cap_s=float(pb.get("cap_s", 10.0)), log=self.log)
            self._probe_cache = {}
        if not hasattr(self, "_dup"):
            self._dup = DupProber(self._prober, cap_s=float(cfg.get("cap_s", 20.0)),
                                  sample_rows=int(cfg.get("sample_rows", 400_000)), log=self.log)
            self._dup_cache = {}
        by_index = {s.index: s for s in u.statements}
        for fc in fcs:
            if fc.error:
                continue
            # v10 fix: fc.sql is the shortened display text; parse the full statement (round-1 dev: a 120-char
            # knex ADD CONSTRAINT UNIQUE was cut, not parsed, and its duplicates were never probed)
            d = derive_unique(by_index[fc.index].sql if fc.index in by_index else fc.sql)
            if d is None:
                continue
            tb = d["table"].split(".")[-1].strip('"').lower()
            if tb not in {t.split(".")[-1].strip('"').lower() for t in self.known}:
                continue
            # production holds the data as it is before the file runs: skip when an earlier statement may change it
            earlier = [s for i, s in by_index.items() if i < fc.index]
            if any(re.search(rf'\b"?{re.escape(tb)}"?\b', s.sql, re.I) and
                   not re.match(r"\s*(SELECT|LOCK|SET|SHOW|ANALYZE|COMMENT|CREATE\s+(UNIQUE\s+)?INDEX)\b", s.sql, re.I)
                   for s in earlier):
                fc.notes.append("duplicate probe skipped: an earlier statement of the file changes the table")
                continue
            key = (d["table"], tuple(d["keys"]), d["where"], d["nnd"], d["pk"])
            if key not in self._dup_cache:
                self._dup_cache[key] = self._dup.check(d)
            r = self._dup_cache[key]
            fc.probe = dict(fc.probe or {}, dup={"status": r["status"], "tier": r.get("tier"),
                                                 "probe_s": round(r.get("seconds") or 0.0, 4),
                                                 "queries": r.get("queries", [])})
            if r["status"] == "duplicates":
                what = "NULL values in a primary-key column" if r.get("sqlstate") == "23502" else "duplicate keys"
                fc.error = (f"production already holds {what} for ({', '.join(d['keys'])}) on {d['table']} "
                            f"(read-only duplicate probe, {r.get('tier')}): the build will fail")
                fc.sqlstate = r.get("sqlstate") or "23505"
                fc.notes.append(fc.error)
            elif r["status"] in ("unique_proven", "unique_checked"):
                fc.notes.append(f"duplicate probe: no duplicates on production ({r['status']}, {r.get('tier')})")

    # ---- v8 read-only probes on production --------------------------------------------

    def _probe_statements(self, ui: int, u: Unit, fcs, eps) -> bool:
        """Replace near-budget twin forecasts of read-dominated blocking statements by a timed read-only probe on
        production x the dev-calibrated phase ratio. Returns True when a forecast changed."""
        from .calib import params as _cp
        from .probe import Prober, derive
        pb = ((_cp() or {}).get("probe")) or {}
        ratios = pb.get("ratio") or {}
        if not ratios:
            return False
        lo_band, hi_band = float(pb.get("band_lo", 0.0)), float(pb.get("band_hi", 1e9))
        if not hasattr(self, "_prober"):
            self._prober = Prober(self.opt.probe_dsn, cap_s=float(pb.get("cap_s", 10.0)), log=self.log)
            self._probe_cache = {}
        pol = self.opt.policy
        changed = False
        for fc in fcs:
            if fc.error or fc.seconds <= 0 or (fc.probe or {}).get("full"):
                continue
            # production holds the data as it is *before* the file runs: a statement whose table an earlier
            # statement of the same file already touched (backfill, new column) is not probed
            tbls = {t.split(".")[-1].strip('"').lower() for t in (fc.tuples_prod or {})}
            if any(re.search(r"\b" + re.escape(t) + r"\b", s.sql, re.I) for s in u.statements if s.index < fc.index
                   for t in tbls if t):
                continue
            rw = pb.get("rw") or {}
            if rw and self._probe_rw(ui, u, fc, eps, rw):
                changed = True
                continue
            ep = next((e for e in eps if e.blocks != "row-write" and e.first_stmt <= fc.index <= e.last_stmt), None)
            if ep is None:
                continue
            budget = pol.budget_for(ep)
            if not self.opt.probe_all and (budget <= 0 or not (lo_band * budget <= ep.seconds <= hi_band * budget)):
                continue
            key = (ui, fc.index)
            if key not in self._probe_cache:
                try:
                    d = derive(next((x.sql for x in u.statements if x.index == fc.index), fc.sql), lookup=self._prober.lookup)
                except Exception:            # noqa: BLE001
                    d = None
                if d is None or d["cls"] not in ratios:
                    self._probe_cache[key] = None
                else:
                    # cap: the probe only has to decide; past budget x margin / ratio the statement is over budget
                    cap = self._prober.cap_s if self.opt.probe_all else \
                        min(self._prober.cap_s, max(0.05, float(pb.get("cap_margin", 3.0)) * budget / ratios[d["cls"]]))
                    # one untimed warm-up first: truth is taken on a warm cache, and the twin's ladder may have pushed
                    # production's pages out of the OS cache on a shared host
                    self._prober.run(d, cap)
                    runs = [self._prober.run(d, cap) for _ in range(int(pb.get("reps", 2)))]
                    self._probe_cache[key] = (d, runs)
            got = self._probe_cache[key]
            if not got:
                continue
            d, runs = got
            if any(r["error"] for r in runs):
                fc.notes.append(f"production probe skipped: {runs[0]['error'] or runs[1]['error']}")
                continue
            secs = sorted(r["seconds"] for r in runs)
            t = secs[0]                               # best of the reps: the unloaded read cost
            timed_out = all(r["timed_out"] for r in runs)
            new = t * float(ratios[d["cls"]])
            if timed_out:
                new = max(new, fc.seconds)
            sig = float(pb.get("sigma", 0.2))
            r0 = new / fc.seconds
            fc.probe = {"cls": d["cls"], "query": d["query"], "probe_s": t, "timed_out": timed_out, "twin_forecast_s": fc.seconds,
                        "ratio": ratios[d["cls"]], "result": runs[0]["result"]}
            fc.seconds, fc.lo, fc.hi = new, new * math.exp(-1.645 * sig), new * math.exp(1.645 * sig)
            fc.notes.append(f"production probe ({d['cls']}): the same read work took {t:.2f} s on production"
                            f"{' (stopped at the cap)' if timed_out else ''}; forecast {new:.2f} s (twin said {new / r0:.2f} s)")
            changed = True
            if pb.get("detect_fail") and d["cls"] in ("check", "not_null", "fk") and not timed_out and isinstance(runs[0]["result"], int) and runs[0]["result"] > 0:
                fc.error = f"{runs[0]['result']} production rows violate the constraint (read-only probe)"
                fc.sqlstate = {"check": "23514", "not_null": "23502", "fk": "23503"}[d["cls"]]
        return changed

    def _probe_rw(self, ui: int, u: Unit, fc, eps, rw: dict) -> bool:
        """v9 probes for UPDATE/DELETE (exact production row count) and table rewrites (physical lower bound)."""
        from .probe import derive_rw
        ep = next((e for e in eps if e.first_stmt <= fc.index <= e.last_stmt), None)
        if ep is None:
            return False
        budget = self.opt.policy.budget_for(ep)
        if budget <= 0 or not (float(rw.get("band_lo", 0.3)) * budget <= ep.seconds <= float(rw.get("band_hi", 3.0)) * budget):
            return False
        key = ("rw", ui, fc.index)
        if key not in self._probe_cache:
            try:
                full_sql = next((x.sql for x in u.statements if x.index == fc.index), fc.sql)   # v10: not the short text
                d = derive_rw(full_sql)
            except Exception:                # noqa: BLE001
                d = None
            if d is not None and d["cls"] == "rewrite_scan":
                rt = {t.split(".")[-1].strip('"').lower() for t in (fc.rewrote or [])}
                if not rt or d["table"].split(".")[-1].strip('"').lower() not in rt:
                    d = None
            if d is not None and d["cls"] == "dml_rows" and ep.blocks != "row-write" and not fc.tuples_prod:
                d = None
            if d is None:
                self._probe_cache[key] = None
            else:
                cap = min(self._prober.cap_s, float(rw.get("cap_margin", 1.5)) * budget) if d["cls"] == "rewrite_scan" \
                    else self._prober.cap_s
                self._prober.run(d, cap)             # warm-up
                self._probe_cache[key] = (d, [self._prober.run(d, cap) for _ in range(int(rw.get("reps", 2)))])
        got = self._probe_cache[key]
        if not got:
            return False
        d, runs = got
        if any(r["error"] for r in runs):
            fc.notes.append(f"production probe skipped: {runs[0]['error'] or runs[-1]['error']}")
            return False
        t = min(r["seconds"] for r in runs)
        timed_out = all(r["timed_out"] for r in runs)
        old = fc.seconds
        if d["cls"] == "rewrite_scan":
            new = max(fc.seconds, t * float(rw.get("lb_factor", 1.0)))
            info = f"a full read of the table on production took {t:.2f} s{' (stopped at the cap)' if timed_out else ''}; " \
                   "a rewrite cannot be faster than that"
        else:
            m_prod = runs[0]["result"]
            tb = d["table"].split(".")[-1].strip('"').lower()
            m_twin = sum(float(v.get("locked_rows") or 0) for k, v in (fc.tuples_prod or {}).items()
                         if k.split(".")[-1].strip('"').lower() == tb)
            if not isinstance(m_prod, int) or m_twin <= 0:
                return False
            r = m_prod / m_twin
            if abs(math.log(max(r, 1e-9))) < math.log(float(rw.get("min_ratio", 1.25))):
                fc.probe = dict(fc.probe or {}, rows={"prod": m_prod, "twin_projection": m_twin, "probe_s": t, "applied": False})
                return False
            r = min(max(r, 0.25), 4.0)
            new = fc.seconds * r
            info = f"production has {m_prod:,} matching rows, the twin projected {m_twin:,.0f}"
        if abs(new - old) < 1e-12:
            fc.probe = dict(fc.probe or {}, **{d["cls"]: {"probe_s": t, "timed_out": timed_out, "applied": False}})
            return False
        f = new / old if old > 0 else 1.0
        fc.probe = dict(fc.probe or {}, **{d["cls"]: {"probe_s": t, "timed_out": timed_out, "applied": True,
                                                       "twin_forecast_s": old, "query": d["query"],
                                                       "result": runs[0]["result"]}})
        fc.seconds, fc.lo, fc.hi = new, fc.lo * f, fc.hi * f
        fc.notes.append(f"production probe ({d['cls']}): {info}; forecast {new:.2f} s (twin said {old:.2f} s)")
        return True

    def _findings(self, u: Unit, rep: FileReport, seed_res: RunResult, ladder: Ladder) -> None:
        pol = self.opt.policy
        by_index = {s.index: s for s in u.statements}
        # 1. failure
        seed_err = next((r for r in seed_res.stmts if r.error), None)
        top_err = next((f for f in rep.statements if f.error), None)
        if seed_err is not None or top_err is not None:
            if seed_err is not None:
                idx, msg, state = seed_err.index, seed_err.error, seed_err.sqlstate or ""
            else:
                idx, msg, state = top_err.index, top_err.error, top_err.sqlstate or ""
            if is_connection_loss(msg, state):
                raise psycopg.OperationalError(msg)
            data_dependent = state[:2] in DATA_ERRORS
            rep.verdict = "fails"
            rep.error = msg
            rep.error_kind = "data" if data_dependent else "certain"
            line = by_index[idx].line if idx in by_index else 0
            if data_dependent:
                text = (f"statement {idx} failed on the twin: {msg}. The twin's values are synthetic, generated "
                        "from production's statistics (null fraction, distinct counts, value ranges), so this "
                        "points at production data that breaks the statement; confirm before relying on it.")
            else:
                text = f"statement {idx} fails: {msg}"
            rep.findings.append(Finding("danger", "fails", text, line))
        # 2. stalls over budget
        worst = 0.0
        for ep in rep.episodes:
            budget = pol.budget_for(ep)
            wait = ep.wait["p90"] if (ep.wait and pol.include_queue) else 0.0
            point = ep.seconds + wait
            judged = (ep.hi + wait) if pol.strict else point
            worst = max(worst, point)
            line = by_index[ep.first_stmt].line if ep.first_stmt in by_index else 0
            what = {"read+write": "reads and writes", "write": "writes", "row-write": "writes to locked rows"}[ep.blocks]
            if judged > budget:
                if ep.blocks == "row-write":
                    msg = (f"{ep.table}: an estimated {ep.rows_fraction:.0%} of rows ({_n(ep.rows_locked)}) stay row-locked for about "
                           f"{_dur(ep.seconds)} (range {_dur(ep.lo)} to {_dur(ep.hi)}); UPDATE and DELETE on those rows wait. "
                           f"Budget {_dur(budget)}.")
                else:
                    via = f" through {ep.via}" if ep.via else ""
                    span = "" if ep.first_stmt == ep.last_stmt else f", held from statement {ep.first_stmt} to {ep.last_stmt}"
                    from .policy import blocked_queries
                    bq = blocked_queries(ep.seconds, pol.profile, ep.table, ep.blocks)
                    msg = (f"{ep.table}: {what} wait about {_dur(ep.seconds)} (range {_dur(ep.lo)} to {_dur(ep.hi)}) "
                           f"under {pretty_mode(ep.mode)}{via}{span}, about {bq:.0f} queued queries. Budget {_dur(budget)}.")
                    if wait > 0:
                        msg += f" Plus about {_dur(wait)} queued behind running transactions (p90)."
                rep.findings.append(Finding("danger", "blocks", msg, line, ep.table))
                if rep.verdict == "safe":
                    rep.verdict = "dangerous"
            elif ep.hi + wait > budget and ep.blocks != "row-write":
                rep.findings.append(Finding("warn", "borderline",
                                            f"{ep.table}: {what} wait about {_dur(point)}, close to the budget of "
                                            f"{_dur(budget)} (range up to {_dur(ep.hi + wait)}).", line, ep.table))
        # v10.1 composition guard: a table's stall must be at least the forecast of every statement inside the episode
        # that itself holds a lock on that table conflicting with the blocked traffic. A violation means the episode was
        # mis-composed (the lockto_2 class of fault): the verdict becomes borderline, never safe.
        self._composition_guard(rep)
        # v5 borderline band: not over budget, but the point forecast is within the band below it
        if rep.verdict == "safe":
            from .calib import params as _cp
            band0 = float(((_cp() or {}).get("borderline_band_lo")) or 0.0)
            ub = ((_cp() or {}).get("ub")) or {}
            for ep in rep.episodes:
                budget = pol.budget_for(ep)
                band = band0
                if ub:
                    # v9 calibrated upper bound: flag when forecast x exp(z x sigma_evidence) reaches the budget, where
                    # sigma depends on the evidence behind the episode (full-size rehearsal / probe / extrapolated twin)
                    sts = [f for f in rep.statements if ep.first_stmt <= f.index <= ep.last_stmt and f.seconds > 0]
                    # v10: only statements that carry a real share of the episode set its uncertainty
                    tot = sum(f.seconds for f in sts)
                    sts = [f for f in sts if f.seconds >= 0.2 * tot] or sts
                    kinds = {("exact" if (f.probe or {}).get("exact") else "full" if (f.probe or {}).get("full")
                              else "probe" if (f.probe or {}).get("probe_s") is not None
                              else "twin") for f in sts} or {"twin"}
                    sg = max(float((ub.get("sigma") or {}).get(k, 0.3)) for k in kinds)
                    band = math.exp(-float(ub.get("z", 1.0)) * sg)
                if band > 0 and budget > 0 and ep.seconds >= band * budget:
                    rep.verdict = "borderline"
                    rep.findings.append(Finding("warn", "borderline-verdict",
                                                f"{ep.table}: forecast {_dur(ep.seconds)} is within the borderline band "
                                                f"({band:.0%} to 100% of the {_dur(budget)} budget); treat as dangerous "
                                                "unless the range below is acceptable.", 0, ep.table))
                    break
        for note in self.intent_notes:
            if any(s.line == note["line"] for s in u.statements):
                rep.findings.append(Finding(note["level"], note["code"], note["message"], note["line"], note.get("table", "")))
        rep.worst_seconds = worst
        rep.total_seconds = sum(f.seconds for f in rep.statements)
        rep.twin_seconds = sum(f.twin_seconds for f in rep.statements)
        rep.wal_bytes = sum(f.wal_bytes for f in rep.statements)
        # 3. advisories
        for f in rep.statements:
            st = by_index.get(f.index)
            line = st.line if st else 0
            for name in f.rewrote:
                t = self.profile["tables"].get(name)
                if t and f.tuples_prod.get(name, {}).get("read", 0) > 0:
                    need = t["heap_bytes"] + t["toast_bytes"] + t["index_bytes"]
                    rep.findings.append(Finding("info", "rewrite",
                                                f"statement {f.index} rewrites {name}: a full copy is written, "
                                                f"about {_bytes(need)} of free disk is needed while it runs.", line, name))
            tmo = parse_timeout_ms(f.statement_timeout) / 1000.0
            if tmo > 0 and f.seconds > tmo:
                rep.findings.append(Finding("danger", "statement-timeout",
                                            f"statement {f.index} needs about {_dur(f.seconds)} but statement_timeout is "
                                            f"{f.statement_timeout}: it will be cancelled, after blocking for that long.", line))
                if rep.verdict == "safe":
                    rep.verdict = "dangerous"
        strong_no_timeout = [ep for ep in rep.episodes if ep.blocks != "row-write"
                             and parse_timeout_ms(ep.lock_timeout) == 0]
        if strong_no_timeout:
            ep = strong_no_timeout[0]
            line = by_index[ep.first_stmt].line if ep.first_stmt in by_index else 0
            extra = ""
            if ep.wait:
                extra = (f" Sampled production activity: the request would have waited {_dur(ep.wait['p90'])} at p90 "
                         f"and {_dur(ep.wait['max'])} at worst, with all conflicting queries queued behind it.")
            rep.findings.append(Finding("warn", "no-lock-timeout",
                                        f"no lock_timeout is set when {pretty_mode(ep.mode)} is requested on {ep.table}: "
                                        "if a long transaction holds the table, the migration waits and every query "
                                        "that conflicts queues behind it. Set lock_timeout and retry." + extra, line, ep.table))
        for ep in rep.episodes:
            if ep.blocks == "row-write" or ep.first_stmt == ep.last_stmt:
                continue
            first = next((f for f in rep.statements if f.index == ep.first_stmt), None)
            if first and ep.seconds > 0 and (ep.seconds - first.seconds) / ep.seconds > 0.5 and ep.seconds > 0.2:
                line = by_index[ep.first_stmt].line if ep.first_stmt in by_index else 0
                rep.findings.append(Finding("warn", "lock-held-across-statements",
                                            f"{pretty_mode(ep.mode)} on {ep.table} is taken by statement {ep.first_stmt} "
                                            f"and kept until the transaction ends at statement {ep.last_stmt}: "
                                            f"{(ep.seconds - first.seconds) / ep.seconds:.0%} of the stall is later statements. "
                                            "Run them in separate transactions.", line, ep.table))
        if rep.wal_bytes > pol.wal_warn_bytes:
            from .lag import lag_seconds
            lag = lag_seconds(rep.wal_bytes, self.profile)
            rep.findings.append(Finding("warn", "wal",
                                        f"about {_bytes(rep.wal_bytes)} of WAL will be written: replica apply lag "
                                        f"about {_dur(lag['seconds'])} (range {_dur(lag['lo'])} to {_dur(lag['hi'])}, "
                                        f"rate {lag['source']})."))

    # ---- v0.10.6 (F1) twin integrity / (F4) strict secondary verdict ------------------------

    def _twin_counts(self, tw) -> dict[str, int] | None:
        if tw is None:
            return None
        if tw.got is not None:
            return tw.got
        try:                                   # a twin kept by an older version: count live
            from .twin import count_requested
            conn = connect(self.builder.dsn, autocommit=True, dbname=tw.dbname, app="lockcast-integrity")
            try:
                tw.got = count_requested(conn, {k: n for k, n in (tw.rows or {}).items() if n})
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            return None
        return tw.got

    def _integrity_gate(self, reports: list[FileReport], m: dict) -> None:
        """A forecast timed on a twin whose touched tables or FK parents did not load is not evidence: verdict
        ``unverified`` (never ``safe``), with the shortfall listed. ``fails`` stays ``fails``."""
        from .twin import integrity_shortfall
        short: dict[str, tuple[int, int]] = {}
        tws = list(m.get("twins") or [])
        if m.get("full") and m["full"].get("twin") is not None:
            tws.append(m["full"]["twin"])
        for tw in tws:
            if self.opt.raw_sql:
                # Every measured size, including a full rehearsal, must
                # be clean. Only all-table discovery gets scoped above.
                self.warnings.extend(f"twin: {w}" for w in tw.warnings if f"twin: {w}" not in self.warnings)
            if self._twin_counts(tw) is None:
                if self.opt.raw_sql:
                    raise RuntimeError("could not verify agent twin row counts")
                continue
            for k, (g, w) in integrity_shortfall(tw, self.opt.integrity_min).items():
                if k not in short or g / max(w, 1) < short[k][0] / max(short[k][1], 1):
                    short[k] = (g, w)
        m["integrity"] = short
        if not short:
            return
        desc = ", ".join(f"{k} {g:,}/{w:,} rows" for k, (g, w) in sorted(short.items()))
        for r in reports:
            r.integrity = {k: [g, w] for k, (g, w) in short.items()}
            r.findings.append(Finding("danger", "twin-integrity",
                                      f"the twin did not load the rows it needs ({desc}; below "
                                      f"{self.opt.integrity_min:.0%} of requested), so the timings are not evidence. "
                                      "Verdict: unverified. See the twin warnings for the cause."))
            if r.verdict != "fails":
                r.verdict = "unverified"

    def _strict_verdict(self, r: FileReport) -> str:
        if r.verdict in ("fails", "unverified", "dangerous"):
            return r.verdict
        pol = self.opt.policy
        for ep in r.episodes:
            wait = ep.wait["p90"] if (ep.wait and pol.include_queue) else 0.0
            if ep.hi + wait > pol.budget_for(ep):
                return "dangerous"
        return r.verdict

    COMPOSITION_TOL = 0.9     # first-sighting lag of the lock observer (a few ms on a tens-of-ms twin run)

    @staticmethod
    def _composition_guard(rep: FileReport) -> None:
        from .model import _impact
        for ep in rep.episodes:
            if ep.blocks == "row-write":
                continue
            cls = "read" if ep.blocks == "read+write" else "write"
            need, who = 0.0, None
            for f in rep.statements:
                if not (ep.first_stmt <= f.index <= ep.last_stmt):
                    continue
                # only locks still held when the statement ends count: those cover the statement from acquisition on.
                # A lock taken and released inside a statement (REINDEX/CREATE INDEX CONCURRENTLY's short swap) is
                # legitimately a fraction of it.
                if any(lk.get("table") == ep.table and lk.get("at_end") and cls in _impact(lk) for lk in (f.locks or [])):
                    if f.seconds > need:
                        need, who = f.seconds, f.index
            if who is None or ep.seconds >= Engine.COMPOSITION_TOL * need:
                continue
            rep.findings.append(Finding("warn", "episode-composition",
                                        f"{ep.table}: the {ep.blocks} stall ({_dur(ep.seconds)}) is shorter than statement "
                                        f"{who} ({_dur(need)}), which itself holds a conflicting lock on the table; the "
                                        "stall forecast is inconsistent, so the file is not judged safe.", 0, ep.table))
            if rep.verdict == "safe":
                rep.verdict = "borderline"

    # ---- public ----------------------------------------------------------------------

    def check(self, files: list[tuple[str, str]]) -> CheckReport:
        t0 = time.time()
        units = make_units(files, self.opt.tx_mode, raw=self.opt.raw_sql)
        from .assessment import assess, outside_clone, rehearse_step
        if any(outside_clone(st) for u in units for st in u.statements):
            # Running only part of an ordered batch would give misleading evidence.
            from . import notwin
            report = notwin.check(self.profile, files, self.opt.tx_mode)
            msg = "The batch contains COPY or a cluster command. No migration SQL ran. Only static checks are shown."
            report.warnings.insert(0, msg)
            for r in report.files:
                r.verdict = r.verdict_strict = worst_verdict([r.verdict, "unverified"])
                r.findings.append(Finding("danger", "outside-clone", msg))
            report.verdict = report.verdict_strict = worst_verdict(r.verdict for r in report.files)
            return report
        self.adopt_intent([u.statements for u in units])
        self.warnings.extend(self.builder.check_server())
        try:
            gone = self.builder.reap_stale()
            if gone:
                self.warnings.append(f"removed {len(gone)} scratch database(s) left by lockcast runs that were killed: "
                                     + ", ".join(g.name for g in gone))
        except Exception:        # noqa: BLE001 - housekeeping must never fail a check
            pass
        if self.opt.manage_server:
            self.builder.quiet_server()
        try:
            m = self.measure(units)
            reports = self.judge(units, m)
            from .calib import params as _cp
            cp = _cp() or {}
            band = float(cp.get("remeasure_band") or 0.0)
            if band > 0 and self._in_band(reports, band, rowwrite=bool(cp.get("remeasure_rowwrite"))):
                n = self.remeasure(units, m, int(cp.get("remeasure_runs") or 3))
                if n:
                    reports = self.judge(units, m)
                # v9 adaptive repetition: still right at the line -> more runs (median of all)
                b2 = float(cp.get("remeasure_band2") or 0.0)
                if n and b2 > 0 and self._in_band(reports, b2, rowwrite=bool(cp.get("remeasure_rowwrite"))):
                    n2 = self.remeasure(units, m, int(cp.get("remeasure_runs2") or 3))
                    if n2:
                        n += n2
                        reports = self.judge(units, m)
                    for r in reports:
                        r.findings.append(Finding("info", "re-measured",
                                                  f"the forecast was within {band:.0%}..{1 / band:.0%} of the budget, so the "
                                                  f"largest twin was run {n} more times and the median of all runs is used."))
            fz = cp.get("fullsize") or {}
            if fz and (self.opt.full_all or self._in_band(reports, 0.0, fz, rowwrite=True)):
                n = self.rehearse_full(units, m, fz)
                if n:
                    reports = self.judge(units, m)
                    rb = fz.get("remeasure_band") or [0.7, 1.0]
                    if len(m["full"]["runs"]) < int(fz.get("remeasure_min_runs", 5)) and \
                            self._in_band(reports, 0.0, {"band_lo": rb[0], "band_hi": rb[1]}, rowwrite=True):
                        pre = [(r.verdict, r.worst_seconds) for r in reports]
                        n += self.remeasure_full(units, m, int(fz.get("remeasure_min_runs", 5)) - len(m["full"]["runs"]))
                        reports = self.judge(units, m)
                        for r, (pv, pw) in zip(reports, pre):   # kept for the dev ablation of the 0.7-1.0 band
                            r.findings.append(Finding("info", "full-remeasure-band",
                                                      f"before the extra full-size runs: verdict {pv}, worst {pw:.4f} s"))
                    for r in reports:
                        r.findings.append(Finding("info", "full-size-rehearsal",
                                                  f"the forecast was near the budget, so the migration was rehearsed {n} "
                                                  f"times on a full-size synthetic copy of {', '.join(m['full']['tables'])} "
                                                  f"({m['full']['fraction']:.0%} of production rows) instead of extrapolating."))
            if self.pace_kept:
                offs = sorted({f"{k} {v}x" for d in self.pace_kept for k, v in d["off"].items()})
                for r in reports:
                    r.findings.append(Finding("warn", "twin-timing-disturbed",
                                              f"{len(self.pace_kept)} twin run(s) ran while this host was off its normal pace "
                                              f"(reference probe {', '.join(offs)} of baseline) even after waiting; the "
                                              f"forecast may be inflated. Re-run on a quiet host."))
            self._integrity_gate(reports, m)
            for u, r in zip(units, reports):
                assess(u, r, self.profile, developer=not self.opt.raw_sql and len(units) == 1,
                       strict_updates=self.opt.strict_updates)
                r.verdict_strict = self._strict_verdict(r)
            if self.opt.fix:
                from .rewrite import attach_fixes
                attach_fixes(self, units, reports, m)
                if len(reports) == 1:
                    rehearse_step(self, reports[0])
        finally:
            self.builder.cleanup(keep_twins=self.opt.keep)
            if self._pacer is not None:
                self._pacer.save()
        plan: TwinPlan = m["plan"]
        twins = m["twins"]
        twin_info = {
            "fraction_of_rows": plan.fraction,
            "bytes": twins[0].bytes if twins else (self._seed.bytes if self._seed else 0),
            "share_of_production": (twins[0].bytes / self.profile["database_bytes"]) if twins else 0.0,
            "budget_bytes": plan.budget_bytes,
            "steps": [{"rows": {k: v for k, v in tw.rows.items() if v}, "bytes": tw.bytes,
                       "build_seconds": round(tw.seconds, 2)} for tw in twins],
            "touched": plan.touched,
            "materialized": plan.closure,
            "notes": plan.notes,
        }
        if m.get("full"):
            fb = m["full"]["bytes"]
            twin_info["full_rehearsal"] = {"rows": {k: v for k, v in m["full"]["rows"].items() if v}, "bytes": fb,
                                           "fraction": m["full"]["fraction"], "runs": len(m["full"]["runs"]),
                                           "build_seconds": round(m["full"]["build_seconds"], 2),
                                           "seconds": round(m["full"]["seconds"], 2)}
            twin_info["share_of_production"] = max(twin_info["share_of_production"], fb / self.profile["database_bytes"])
        verdict = worst_verdict([r.verdict for r in reports])
        if m.get("integrity"):
            twin_info["integrity"] = {k: list(v) for k, v in m["integrity"].items()}
        return CheckReport(version=__version__, files=reports, verdict=verdict, twin=twin_info,
                           profile={"database": self.profile.get("database"),
                                    "created_at": self.profile.get("created_at"),
                                    "server_version": self.profile.get("server_version"),
                                    "database_bytes": self.profile.get("database_bytes"),
                                    "has_workload": bool(self.profile.get("workload"))},
                           warnings=self.warnings, elapsed_s=time.time() - t0, policy={k: v for k, v in vars(self.opt.policy).items() if k != "profile"},
                           clock=CLOCK, speed_factor=self.opt.speed_factor,
                           verdict_strict=worst_verdict([r.verdict_strict or r.verdict for r in reports]))


_SLEEP = re.compile(r"^\s*SELECT\s+(?:pg_catalog\.)?pg_sleep\s*\(\s*([0-9]*\.?[0-9]+)\s*\)\s*;?\s*$", re.I)


VERDICT_ORDER = ("safe", "borderline", "unverified", "dangerous", "fails")


def worst_verdict(verdicts) -> str:
    out = "safe"
    for v in verdicts:
        if v in VERDICT_ORDER and VERDICT_ORDER.index(v) > VERDICT_ORDER.index(out):
            out = v
    return out


def _exact_sleep(fcs) -> None:
    """v10: ``SELECT pg_sleep(x)`` takes x seconds on any host: no twin extrapolation, class factor or host speed."""
    for fc in fcs:
        m = _SLEEP.match(fc.sql or "")
        if not m or fc.error:
            continue
        x = float(m.group(1))
        fc.seconds, fc.lo, fc.hi = x + 0.002, x, x * 1.01 + 0.01
        fc.probe = {"exact": {"sleep_s": x}}
        fc.notes.append(f"pg_sleep({x:g}): exact wall time, not extrapolated")


def _dur(s: float) -> str:
    if s < 0.001:
        return "0 ms"
    if s < 1:
        return f"{s * 1000:.0f} ms"
    if s < 60:
        return f"{s:.1f} s"
    if s < 3600:
        return f"{int(s // 60)} min {int(s % 60):02d} s"
    return f"{int(s // 3600)} h {int((s % 3600) // 60):02d} min"


def _bytes(b: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return f"{b:.0f} {unit}" if unit in ("B", "kB") else f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"


def _n(x: float) -> str:
    return f"{int(round(x)):,}"
