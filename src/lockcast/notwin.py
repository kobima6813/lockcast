"""Fast no-twin mode: size-aware stall estimate from the profile, no scratch Postgres."""
from __future__ import annotations

import re
import time

from pglast import ast, parse_sql

from . import __version__
from .engine import CheckReport, FileReport, Finding, make_units
from .model import Episode, StmtForecast
from .policy import budget_seconds, is_dangerous

DEFAULT_PAGES_PER_S = 20_000  # ~160 MB/s of 8 kB pages


def _pages_per_s(profile: dict) -> float:
    """Pages per second the estimate assumes for a table-rewriting or index-building statement.

    The profile's seq benchmark times a *cached* count(*) (about 1M pages/s), which is 50 to 100 times faster than an index
    build or a type rewrite on a real table (measured: CREATE INDEX on a 28k-page table took 1.05 s, 21 ms was estimated
    that way). So the benchmark may only make the estimate more cautious, never faster than 160 MB/s.
    """
    bench = profile.get("host_benchmark") or {}
    seq = (bench.get("seq") or {}).get("seconds")
    if seq and seq > 0:
        return min(8192.0 / float(seq), float(DEFAULT_PAGES_PER_S))
    return float(DEFAULT_PAGES_PER_S)


def _pages(table: dict) -> float:
    return max(((table.get("heap_bytes") or 0) + (table.get("toast_bytes") or 0)) / 8192.0, 1.0)


def _key(name: str, tables: dict) -> str | None:
    if not name:
        return None
    if name in tables:
        return name
    if "." not in name and f"public.{name}" in tables:
        return f"public.{name}"
    hits = [k for k in tables if k.endswith("." + name) or k == name]
    return hits[0] if len(hits) == 1 else None


_REL = re.compile(
    r"""(?:ALTER\s+TABLE|CREATE\s+(?:UNIQUE\s+)?INDEX(?:\s+CONCURRENTLY)?(?:\s+IF\s+NOT\s+EXISTS)?\s+\S+\s+ON|REINDEX\s+(?:TABLE|INDEX)|CLUSTER|VACUUM(?:\s+FULL)?|LOCK\s+TABLE|UPDATE|DELETE\s+FROM|TRUNCATE|REFRESH\s+MATERIALIZED\s+VIEW|DROP\s+TABLE)\s+(?:ONLY\s+)?(?:"?(\w+)"?\.)?"?(\w+)"?""",
    re.I,
)
_CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:(\w+)\.)?(\w+)", re.I)


def _rv(rv) -> str | None:
    if rv is None or not getattr(rv, "relname", None):
        return None
    return f"{rv.schemaname or 'public'}.{rv.relname}"


def _ast_relations(node) -> list[str] | None:
    """Tables a statement locks, read from the parse tree so that case folding, quoting and schemas are exactly
    what Postgres does. None means: this statement type is not handled here, fall back to the text patterns."""
    if isinstance(node, (ast.AlterTableStmt, ast.IndexStmt, ast.ClusterStmt, ast.UpdateStmt, ast.DeleteStmt,
                         ast.RefreshMatViewStmt, ast.RenameStmt)):
        r = _rv(getattr(node, "relation", None))
        return [r] if r else []
    if isinstance(node, ast.ReindexStmt):
        r = _rv(getattr(node, "relation", None))
        return [r] if r else []
    if isinstance(node, ast.VacuumStmt):
        return [r for r in (_rv(getattr(v, "relation", None)) for v in node.rels or ()) if r]
    if isinstance(node, (ast.LockStmt, ast.TruncateStmt)):
        return [r for r in (_rv(x) for x in node.relations or ()) if r]
    if isinstance(node, ast.DropStmt):
        if str(getattr(node.removeType, "name", node.removeType)).endswith("OBJECT_TABLE"):
            out = []
            for o in node.objects or ():
                names = [getattr(x, "sval", "") for x in (getattr(o, "items", None) or o or ())]
                if names:
                    out.append(f"{names[-2] if len(names) > 1 else 'public'}.{names[-1]}")
            return out
        return []
    if isinstance(node, (ast.SelectStmt, ast.InsertStmt, ast.CreateStmt, ast.TransactionStmt, ast.VariableSetStmt,
                         ast.CreateExtensionStmt)):
        return []
    return None


def _created(sql: str) -> str | None:
    m = _CREATE_TABLE.search(sql)
    if not m:
        return None
    return f"{m.group(1) or 'public'}.{m.group(2)}"


def _is_blocking(sql: str) -> tuple[bool, str]:
    u = sql.upper()
    if re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY", u) or "NOT VALID" in u:
        return False, "ShareUpdateExclusiveLock"
    if re.search(r"VACUUM\s+FULL|CLUSTER |REINDEX |TRUNCATE |DROP\s+TABLE|REFRESH\s+MATERIALIZED\s+VIEW(?!\s+CONCURRENTLY)", u):
        return True, "AccessExclusiveLock"
    if re.search(r"ALTER\s+TABLE", u) and re.search(r"TYPE |SET\s+NOT\s+NULL|ADD\s+CONSTRAINT|ADD\s+COLUMN|ENABLE\s+ROW|REPLICA\s+IDENTITY|DROP\s+COLUMN", u):
        return True, "AccessExclusiveLock"
    if re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX(?!\s+CONCURRENTLY)", u):
        return True, "ShareLock"
    if re.search(r"\bUPDATE\b|\bDELETE\b", u):
        return True, "RowExclusiveLock"
    return False, "AccessShareLock"


def check(profile: dict, files: list[tuple[str, str]], tx_mode: str = "auto") -> CheckReport:
    t0 = time.time()
    units = make_units(files, tx_mode)
    tables = profile.get("tables") or {}
    rate = _pages_per_s(profile)
    new_tables: set[str] = set()
    reports = []
    warnings = ["no-twin mode: duration is a rough estimate from table size at an assumed 160 MB/s, not measured. It errs towards flagging. Pass --twin-dsn for a measured forecast"]
    for u in units:
        fcs, episodes, findings = [], [], []
        worst = 0.0
        syntax_error = None
        in_tx = False
        for st in u.statements:
            if syntax_error is None and st.parse_error:
                syntax_error = f"line {st.line}: syntax error, Postgres would reject this statement ({st.parse_error})"
            if syntax_error is None:
                try:
                    parse_sql(st.sql)
                except Exception as exc:      # noqa: BLE001  pglast.ParseError and friends
                    syntax_error = f"line {st.line}: syntax error, Postgres would reject this statement ({str(exc).splitlines()[0]})"
            created = _created(st.sql)
            if created:
                new_tables.add(created)
            rels = _ast_relations(st.node) if st.node is not None else None
            if rels is None:
                rels = []
                m = _REL.search(st.sql)
                if m:
                    rels = [f"{m.group(1) or 'public'}.{m.group(2)}"]
            rels = [_key(r, tables) or r for r in rels]
            rel = rels[0] if rels else None
            blocking, mode = _is_blocking(st.sql) if (rels or st.node is None or isinstance(st.node, ast.DoStmt)) else (False, "AccessShareLock")
            if (st.no_tx and (u.tx_mode == "file" or in_tx)) and syntax_error is None:
                syntax_error = (f"line {st.line}: {st.kind} cannot run inside a transaction block, Postgres would "
                                f"reject it (this file runs in one transaction; mark it no-transaction)")
            if st.tx == "begin":
                in_tx = True
            elif st.tx == "end":
                in_tx = False
            per_rel: list[tuple[str, float]] = []
            if blocking:
                for rel in dict.fromkeys(rels):
                    if rel in new_tables:
                        continue
                    t = tables.get(rel) or {}
                    if not t:
                        msg = (f"{rel} is not in the profile (wrong name, schema or case, or the profile is old): "
                               f"line {st.line} was not judged")
                        if msg not in warnings:
                            warnings.append(msg)
                        continue
                    sec = _pages(t) / max(rate, 1.0)
                    # catalog-only ALTER (ADD COLUMN constant, RLS, replica identity) is cheap
                    uq = st.sql.upper()
                    if re.search(r"ADD\s+COLUMN", uq) and not re.search(r"DEFAULT\s+\w+\(|GENERATED|IDENTITY|volatile", st.sql, re.I):
                        if "NOT NULL" not in uq or "DEFAULT" in uq:
                            sec = min(sec, 0.01)
                    if re.search(r"ENABLE\s+ROW LEVEL|REPLICA\s+IDENTITY|SET\s+\(|SET\s+DEFAULT|RENAME\s+", uq):
                        sec = min(sec, 0.01)
                    per_rel.append((rel, sec))
            seconds = max((x for _, x in per_rel), default=0.0)
            lo, hi = seconds * 0.5, seconds * 2.0
            fc = StmtForecast(
                index=st.index, line=st.line, sql=st.sql, kind="ddl",
                twin_seconds=0.0, seconds=seconds, lo=lo, hi=hi,
                scaling="linear" if seconds > 0.05 else "constant",
                growth=1.0, work_twin=0.0, work_prod=0.0, tuples_prod={}, locks=[], rewrote=[], wal_bytes=0.0,
            )
            fcs.append(fc)
            for rel, sec in per_rel:
                if sec <= 0:
                    continue
                blocks = "write" if mode in ("ShareLock", "ShareRowExclusiveLock", "RowExclusiveLock") else "read+write"
                if mode == "RowExclusiveLock":
                    blocks = "row-write"
                ep = Episode(table=rel, blocks=blocks, mode=mode, via="", first_stmt=st.index, last_stmt=st.index,
                             seconds=sec, lo=sec * 0.5, hi=sec * 2.0, twin_seconds=0.0)
                episodes.append(ep)
                worst = max(worst, sec)
        verdict = "safe"
        for ep in episodes:
            budget = budget_seconds(profile, ep.table, ep.blocks)
            if is_dangerous(ep.seconds, profile, ep.table, ep.blocks):
                verdict = "dangerous"
                findings.append(Finding(
                    "danger", "blocks",
                    f"{ep.table}: no-twin estimate, traffic waits about {ep.seconds:.2f} s "
                    f"(range {ep.lo:.2f} s to {ep.hi:.2f} s) under {ep.mode}. Budget {budget:.2f} s.",
                    0, ep.table,
                ))
        rep = FileReport(path=u.path, tx_mode=u.tx_mode, verdict=verdict, statements=fcs, episodes=episodes,
                         findings=findings, worst_seconds=worst, total_seconds=sum(f.seconds for f in fcs))
        if syntax_error:
            rep.verdict, rep.error, rep.error_kind = "fails", syntax_error, "certain"
            rep.findings.append(Finding("danger", "fails", syntax_error, 0))
        reports.append(rep)
    verdict = "safe"
    for r in reports:
        if r.verdict == "dangerous" and verdict != "fails":
            verdict = "dangerous"
        if r.verdict == "fails":
            verdict = "fails"
    return CheckReport(
        version=__version__, files=reports, verdict=verdict,
        twin={"bytes": 0, "share_of_production": 0.0, "steps": [], "notes": ["no-twin"]},
        profile={"database": profile.get("database"), "created_at": profile.get("created_at"),
                 "server_version": profile.get("server_version"), "database_bytes": profile.get("database_bytes"),
                 "has_workload": bool(profile.get("workload"))},
        warnings=warnings, elapsed_s=time.time() - t0, policy={},
    )
