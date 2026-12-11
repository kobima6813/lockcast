"""lockcast tune (v5): workload-driven index suggestions that are *measured*, not assumed.

Pipeline (all before production is touched):
  1. parse the workload (one statement per line) and derive candidate B-tree indexes per table:
     equality columns + one range/ORDER BY column, partial variants on low-cardinality constants,
     expression indexes (lower(col) = ...);
  2. build a statistical twin of the touched tables at two sizes, time every statement before and
     with each candidate, and extrapolate each statement's time to production row counts from the
     two sizes (t ~ rows^e);
  3. greedily pick candidates by forecast production time saved; verify the final set on the twin
     (no statement slower, identical results, schema diff = only the new indexes);
  4. forecast each index's own production cost with lockcast's engine (plain-build stall and the
     CREATE INDEX CONCURRENTLY rewrite, which must verify) and emit a zero-downtime apply plan.
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics
import time
from dataclasses import dataclass, field

from pglast import ast, parse_sql
from pglast.enums import A_Expr_Kind, BoolExprType, NullTestType, SortByDir
from pglast.stream import RawStream

from . import cleanup as _cleanup
from .pgconn import connect
from .twin import TwinBuilder, plan_twin, planner_settings, session_settings
from .verify import diff_fingerprints, schema_fingerprint

MIN_GAIN_FRACTION = 0.20      # a statement must get at least 20% faster ...
MIN_GAIN_S = 0.005            # ... and save at least 5 ms (production forecast)
REGRESS_FRACTION = 0.20
REGRESS_S = 0.020
LOW_CARD = 20                 # n_distinct at or below this -> candidate for a partial predicate


def q(name: str) -> str:
    return name if re.fullmatch(r"[a-z_][a-z0-9_]*", name) else '"' + name.replace('"', '""') + '"'


def _deparse(node) -> str:
    return RawStream()(node)


@dataclass
class Use:
    table: str                                   # schema-qualified key in the profile
    eq: list = field(default_factory=list)       # (col_or_expr, const_sql)
    rng: list = field(default_factory=list)      # col
    order: list = field(default_factory=list)    # (col, desc)
    limit: bool = False
    join: list = field(default_factory=list)     # col
    group: list = field(default_factory=list)    # GROUP BY col
    agg: list = field(default_factory=list)      # columns read by aggregates (covering candidates)
    minmax: list = field(default_factory=list)   # v7: columns under min()/max() (an ORDER BY ... LIMIT 1 in disguise)


@dataclass
class Candidate:
    table: str
    keys: list
    where: str | None = None
    name: str = ""
    sources: set = field(default_factory=set)    # statement indexes it was derived from
    include: list = field(default_factory=list)  # v7: covering columns (INCLUDE)
    am: str = "btree"                            # v0.10.5: hash/BRIN when measured-row pricing is smaller
    ff: int | None = None                        # v0.10.6: write-aware fillfactor (fillfactor.py); None = default

    def ddl(self, concurrently: bool = False) -> str:
        cols = ", ".join(self.keys)
        inc = f" INCLUDE ({', '.join(self.include)})" if self.include else ""
        w = f" WHERE {self.where}" if self.where else ""
        c = " CONCURRENTLY" if concurrently else ""
        using = f" USING {self.am}" if (self.am and self.am != "btree") else ""
        wff = f" WITH (fillfactor = {self.ff})" if self.ff else ""
        return f"CREATE INDEX{c} {q(self.name)} ON {self.table}{using} ({cols}){inc}{wff}{w}"

    @property
    def sig(self):
        return (self.table, tuple(self.keys), self.where or "", tuple(self.include))


def parse_workload(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("--"):
            out.append(s.rstrip(";"))
    return out


def _table_key(profile, rv) -> str | None:
    schema = rv.schemaname or "public"
    k = f"{schema}.{rv.relname}"
    return k if k in profile["tables"] else None


def _col(profile, node, aliases, default_table):
    """ColumnRef -> (table_key, column) or None."""
    if not isinstance(node, ast.ColumnRef):
        return None
    parts = [getattr(f, "sval", None) for f in node.fields]
    if any(p is None for p in parts):
        return None
    if len(parts) == 2:
        t = aliases.get(parts[0])
        return (t, parts[1]) if t else None
    if len(parts) == 1:
        col = parts[0]
        for t in aliases.values():
            if any(c["name"] == col for c in profile["tables"][t]["columns"]):
                return t, col
        return (default_table, col) if default_table else None
    return None


def _is_const(n) -> bool:
    if isinstance(n, ast.A_Const):
        return True
    if isinstance(n, ast.TypeCast):
        return _is_const(n.arg)
    return False


def _json_expr(profile, node, aliases, default):
    """v7: (table, index-expression) for col->>'key' / col->'key' / (col->>'key')::type, else None."""
    cast = None
    n = node
    if isinstance(n, ast.TypeCast):
        cast, n = n.typeName, n.arg
    if isinstance(n, ast.A_Expr) and n.kind == A_Expr_Kind.AEXPR_OP and n.name and n.name[0].sval in ("->>", "->") \
            and _is_const(n.rexpr):
        c = _col(profile, n.lexpr, aliases, default)
        if c:
            inner = f"{q(c[1])} {n.name[0].sval} {_deparse(n.rexpr)}"
            if cast is not None:
                return c[0], f"(({inner})::{_deparse(cast)})"
            return c[0], f"({inner})"
    return None


def analyze(profile: dict, sql: str) -> dict[str, Use]:
    stmt = parse_sql(sql)[0].stmt
    aliases: dict[str, str] = {}
    uses: dict[str, Use] = {}
    where = None
    sort = []
    limit = False

    def add_rel(rv):
        k = _table_key(profile, rv)
        if k:
            aliases[(rv.alias.aliasname if rv.alias else rv.relname)] = k
            aliases.setdefault(rv.relname, k)
            uses.setdefault(k, Use(k))

    def walk_from(n):
        if isinstance(n, ast.RangeVar):
            add_rel(n)
        elif isinstance(n, ast.JoinExpr):
            walk_from(n.larg)
            walk_from(n.rarg)
            if n.quals is not None:
                quals.append(n.quals)

    quals: list = []
    group_nodes: list = []
    agg_nodes: list = []
    minmax_nodes: list = []
    if isinstance(stmt, ast.SelectStmt):
        for f in stmt.fromClause or ():
            walk_from(f)
        where = stmt.whereClause
        sort = list(stmt.sortClause or ())
        limit = stmt.limitCount is not None
        group_nodes = list(stmt.groupClause or ())
        agg_nodes = []
        for rt in stmt.targetList or ():
            v = getattr(rt, "val", None)
            if isinstance(v, ast.FuncCall) and not v.agg_star:
                agg_nodes += list(v.args or ())
                if v.funcname[-1].sval.lower() in ("min", "max") and len(v.args or ()) == 1:
                    minmax_nodes.append(v.args[0])
    elif isinstance(stmt, (ast.UpdateStmt, ast.DeleteStmt)):
        add_rel(stmt.relation)
        where = stmt.whereClause
    else:
        return {}
    default = next(iter(uses), None) if len(uses) == 1 else None
    if where is not None:
        quals.append(where)

    def conj(n):
        if isinstance(n, ast.BoolExpr) and n.boolop == BoolExprType.AND_EXPR:
            for a in n.args:
                yield from conj(a)
        else:
            yield n

    for top in quals:
        for p in conj(top):
            if isinstance(p, ast.A_Expr):
                op = p.name[0].sval if p.name else ""
                L, R = p.lexpr, p.rexpr
                if p.kind == A_Expr_Kind.AEXPR_OP and op == "=":
                    lc, rc = _col(profile, L, aliases, default), _col(profile, R, aliases, default)
                    if lc and rc:
                        uses[lc[0]].join.append(lc[1])
                        uses[rc[0]].join.append(rc[1])
                        continue
                    if lc and _is_const(R):
                        uses[lc[0]].eq.append((lc[1], _deparse(R)))
                        continue
                    if rc and _is_const(L):
                        uses[rc[0]].eq.append((rc[1], _deparse(L)))
                        continue
                    je = _json_expr(profile, L, aliases, default)
                    if je and _is_const(R):
                        uses[je[0]].eq.append((je[1], _deparse(R)))
                        continue
                    if isinstance(L, ast.FuncCall) and _is_const(R) and len(L.args or ()) == 1:
                        fn = L.funcname[-1].sval.lower()
                        ac = _col(profile, L.args[0], aliases, default)
                        if ac and fn in ("lower", "upper"):
                            uses[ac[0]].eq.append((f"{fn}({q(ac[1])})", _deparse(R)))
                        continue
                if p.kind == A_Expr_Kind.AEXPR_OP and op in ("<", ">", "<=", ">="):
                    lc = _col(profile, L, aliases, default) or _col(profile, R, aliases, default)
                    if lc:
                        uses[lc[0]].rng.append(lc[1])
                    else:
                        je = _json_expr(profile, L, aliases, default) or _json_expr(profile, R, aliases, default)
                        if je:
                            uses[je[0]].rng.append(je[1])
                    continue
                if p.kind == A_Expr_Kind.AEXPR_IN and op == "=":
                    lc = _col(profile, L, aliases, default)
                    if lc:
                        uses[lc[0]].eq.append((lc[1], "IN"))
                    continue
                if p.kind in (A_Expr_Kind.AEXPR_BETWEEN,):
                    lc = _col(profile, L, aliases, default)
                    if lc:
                        uses[lc[0]].rng.append(lc[1])
                    else:
                        je = _json_expr(profile, L, aliases, default)
                        if je:
                            uses[je[0]].rng.append(je[1])
                    continue
            if isinstance(p, ast.NullTest):
                c = _col(profile, p.arg, aliases, default)
                if c:
                    isnull = p.nulltesttype == NullTestType.IS_NULL
                    uses[c[0]].eq.append((c[1], "IS NULL" if isnull else "IS NOT NULL"))
                continue
            c = _col(profile, p, aliases, default)
            if c:                                   # bare boolean column
                uses[c[0]].eq.append((c[1], "true"))
    for sb in sort:
        c = _col(profile, sb.node, aliases, default)
        if c:
            uses[c[0]].order.append((c[1], sb.sortby_dir == SortByDir.SORTBY_DESC))
    for g in group_nodes:
        c = _col(profile, g, aliases, default)
        if c and c[1] not in uses[c[0]].group:
            uses[c[0]].group.append(c[1])
    for a in agg_nodes:
        c = _col(profile, a, aliases, default)
        if c and c[1] not in uses[c[0]].agg:
            uses[c[0]].agg.append(c[1])
    for a in minmax_nodes:
        c = _col(profile, a, aliases, default)
        if c and c[1] not in uses[c[0]].minmax:
            uses[c[0]].minmax.append(c[1])
    for u in uses.values():
        u.limit = limit
    return uses


def _stats(profile, table, col):
    for c in profile["tables"][table]["columns"]:
        if c["name"] == col:
            return c
    return None


def _ndistinct(profile, table, col) -> float:
    c = _stats(profile, table, col)
    if not c:
        return 1e9
    if c.get("typname") == "bool":
        return 2
    nd = (c.get("stats") or {}).get("n_distinct")
    rows = profile["tables"][table]["rows"] or 1
    try:
        nd = float(nd)
    except (TypeError, ValueError):
        if c.get("typtype") == "e":
            return 8          # enum without stats: few labels
        return 1e9
    return -nd * rows if nd < 0 else nd


def _null_frac(profile, table, col) -> float:
    c = _stats(profile, table, col)
    return float(((c or {}).get("stats") or {}).get("null_frac") or 0.0)


def _plain(colexpr: str) -> str | None:
    return colexpr if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", colexpr) else None


def candidates(profile: dict, workload: list[str]) -> tuple[list[Candidate], dict[int, dict]]:
    cands: dict[tuple, Candidate] = {}
    uses_by_stmt: dict[int, dict] = {}

    def add(table, keys, where, src, include=None):
        if not keys:
            return
        keys = [k if not _plain(k) else q(k) for k in keys]
        include = [q(c) for c in (include or []) if _plain(c) and q(c) not in keys]
        # skip if an existing non-partial index already starts with these keys
        for ix in profile["tables"][table].get("indexes") or []:
            if ix.get("partial") or ix.get("has_expr"):
                continue
            cols = [q(c) for c in (ix.get("cols") or [])]
            if where is None and not include and cols[:len(keys)] == keys:
                return
        c = Candidate(table, keys, where, include=include)
        c = cands.setdefault(c.sig, c)
        c.sources.add(src)

    for i, sql in enumerate(workload):
        try:
            uses = analyze(profile, sql)
        except Exception:
            uses = {}
        uses_by_stmt[i] = uses
        for t, u in uses.items():
            eq = list(dict.fromkeys(e[0] for e in u.eq))
            eq.sort(key=lambda c: -_ndistinct(profile, t, c) if _plain(c) else -1e12)
            tail_order = [u.order[0][0]] if (u.order and u.limit) else []
            tail_rng = [c for c in dict.fromkeys(u.rng) if c not in eq][:1]
            for tail in ([*tail_order], [*tail_rng], []):
                add(t, eq + [c for c in tail if c not in eq], None, i)
            # partial variants: move one low-cardinality constant into WHERE
            for col, const in u.eq:
                nullpart = const.startswith("IS ") and _null_frac(profile, t, col) >= 0.5 and const == "IS NOT NULL" \
                    or const == "IS NULL" and _null_frac(profile, t, col) <= 0.5
                if not _plain(col) or (_ndistinct(profile, t, col) > LOW_CARD and not nullpart):
                    continue
                rest = [c for c in eq if c != col]
                if const == "IN":
                    continue
                pred = (f"{q(col)}" if const == "true" else f"{q(col)} {const}" if const.startswith("IS ")
                        else f"{q(col)} = {const}")
                for tail in (tail_order, tail_rng):
                    keys = rest + [c for c in tail if c not in rest]
                    if keys:
                        add(t, keys, pred, i)
            for col in u.join:
                add(t, [col], None, i)
                if eq:
                    add(t, eq + [col] if col not in eq else eq, None, i)
            # covering candidate for index-only GROUP BY / aggregate scans (planner-agnostic: the twin decides)
            if u.group or (u.agg and eq):
                cover = eq + [c for c in tail_rng + u.group if c not in eq]
                cover += [c for c in u.agg if c not in cover]
                add(t, cover, None, i)
            # v7: min()/max() is ORDER BY col LIMIT 1: equality keys then the aggregated column, the other filter
            # columns INCLUDEd so the backward index scan can test them without the heap
            for mcol in u.minmax:
                if _plain(mcol) and mcol not in eq:
                    other = [c for c in dict.fromkeys(u.rng) if c != mcol and _plain(c)]
                    add(t, eq + [mcol], None, i, include=other)
                    add(t, eq + [mcol], None, i)
            # v7: equality-then-range key order with the aggregated columns covered (INCLUDE)
            if u.agg and (eq or tail_rng):
                rng_all = [c for c in dict.fromkeys(u.rng) if c not in eq and _plain(c)][:1]
                inc = [c for c in u.agg if _plain(c) and c not in eq + rng_all]
                if inc:
                    add(t, eq + rng_all, None, i, include=inc)
                    if rng_all and eq:
                        add(t, rng_all + eq, None, i, include=inc)
            if u.group or (u.agg and eq):
                pass
            elif u.agg and _plain(u.agg[0]):
                # v6: aggregate over a range or the whole table: an index-only scan of a narrow covering index
                # can replace the heap scan (only kept if the twin measures it faster)
                add(t, tail_rng + [c for c in u.agg if c not in tail_rng], None, i)
    out = list(cands.values())
    for n, c in enumerate(out):
        base = c.table.split(".")[-1]
        cols = "_".join(re.sub(r"[^a-z0-9]+", "_", k.lower()).strip("_") for k in c.keys)
        c.name = f"lct_{base}_{cols}" + ("_p" if c.where else "") + ("_inc" if c.include else "")
        c.name = c.name[:58] + f"_{n}"
    return out, uses_by_stmt


# ----------------------------------------------------------------------------------- twin timing

def _top_split(s: str, sep: str) -> list[str]:
    out, depth, quoted, i, last = [], 0, False, 0, 0
    S = s.upper()
    while i < len(s):
        ch = s[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and S.startswith(sep, i):
                out.append(s[last:i]); last = i + len(sep); i += len(sep); continue
        i += 1
    out.append(s[last:])
    return out


def tie_rewrite(sql: str):
    """v6: SELECT ... ORDER BY k LIMIT n -> (same query also projecting the order keys, #keys, n), else None."""
    s = " ".join(sql.strip().rstrip(";").split())
    if not re.match(r"SELECT\b", s, re.I):
        return None
    parts = _top_split(s, " ORDER BY ")
    if len(parts) != 2:
        return None
    head, tail = parts
    lim = re.match(r"(.*?)\s+LIMIT\s+(\d+)\s*$", tail, re.I | re.S)
    if not lim:
        return None
    keys = [re.sub(r"\s+(ASC|DESC)?\s*(NULLS\s+(FIRST|LAST))?\s*$", "", k.strip(), flags=re.I) for k in _top_split(lim.group(1), ",")]
    hp = _top_split(head, " FROM ")
    if len(hp) < 2:
        return None
    proj = ", ".join(f"({k}) AS __lct_k{i}" for i, k in enumerate(keys))
    return (hp[0] + ", " + proj + " FROM " + " FROM ".join(hp[1:]) + " ORDER BY " + lim.group(1) + " LIMIT " + lim.group(2),
            len(keys), int(lim.group(2)))


def result_digest(conn, sql: str) -> str:
    """v6 tie-aware digest: with ORDER BY ... LIMIT n, rows tied with the last returned row's order key are any
    valid answer, so the digest covers the rows strictly before that key plus the multiset of all order keys.
    Otherwise the row multiset."""
    rw = tie_rewrite(sql)
    if rw is not None:
        try:
            qsql, m, n = rw
            rows = conn.execute(qsql).fetchall()
            keys = [tuple(r[-m:]) for r in rows]
            body = [tuple(r[:-m]) for r in rows]
            if len(rows) < n:
                part = sorted(repr(b) for b in body)
            else:
                part = sorted(repr(b) for b, k in zip(body, keys) if k != keys[-1])
            allk = sorted(repr(k) for k in keys)
            return "t:" + hashlib.sha256(("\n".join(part) + "\n#keys\n" + "\n".join(allk)).encode()).hexdigest()[:16]
        except Exception:
            pass
    rows = conn.execute(sql).fetchall()
    return hashlib.sha256("\n".join(sorted(repr(x) for x in rows)).encode()).hexdigest()[:16]


def examined(conn, sql: str) -> float | None:
    """v6: rows the executor looked at (returned + removed by filters/rechecks, times loops) from EXPLAIN ANALYZE.
    Deterministic, unlike millisecond timings, so it gives a clean size exponent for extrapolation."""
    if not re.match(r"\s*SELECT\b", sql, re.I):
        return None
    try:
        plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql).fetchone()[0]
    except Exception:
        return None
    if isinstance(plan, str):
        import json as _json
        plan = _json.loads(plan)
    tot = 0.0

    def walk(n):
        nonlocal tot
        loops = float(n.get("Actual Loops") or 1)
        tot += (float(n.get("Actual Rows") or 0) + float(n.get("Rows Removed by Filter") or 0)
                + float(n.get("Rows Removed by Index Recheck") or 0)) * loops
        for ch in n.get("Plans") or ():
            walk(ch)
    walk(plan[0]["Plan"])
    return tot


def _timed(conn, sql: str, reps: int, rollback: bool) -> tuple[float, str]:
    ts = []
    digest = ""
    for r in range(reps + 1):
        t0 = time.perf_counter()
        if rollback:
            conn.execute("BEGIN")
            cur = conn.execute(sql)
            n = cur.rowcount
            conn.execute("ROLLBACK")
            digest = f"rows={n}"
        else:
            conn.execute(sql).fetchall()
        dt = time.perf_counter() - t0
        if r > 0:
            ts.append(dt)
    if not rollback:
        digest = result_digest(conn, sql)
    return statistics.median(ts), digest


def _is_dml(sql: str) -> bool:
    return bool(re.match(r"\s*(UPDATE|DELETE|INSERT)\b", sql, re.I))


class Tuner:
    def __init__(self, profile: dict, twin_dsn: str, prefix: str = "lctune", reps: int = 3, log=print,
                 budget_fraction: float = 0.05, probe_dsn: str | None = None):
        self.profile, self.twin_dsn, self.prefix, self.reps, self.log = profile, twin_dsn, prefix, reps, log
        self.budget_fraction = budget_fraction
        self.probe_dsn = probe_dsn            # v8: read-only build-cost probes on production (see probe.py)
        self.builder = TwinBuilder(profile, twin_dsn, prefix=prefix, log=lambda *a: None)

    def _session(self, conn, frac):
        for s in session_settings(self.profile, frac, self.builder.version) + planner_settings(self.profile, frac):
            conn.execute(s)
        conn.execute("SET statement_timeout = '120s'")

    def measure_all(self, workload, cands, uses):
        """Time every statement at two twin sizes: baseline and with each candidate (one at a time)."""
        touched = sorted({t for u in uses.values() for t in u})
        self.builder.check_server()
        plan = plan_twin(self.profile, set(touched), self.budget_fraction, 2 << 30, 50_000, 3)
        steps = [plan.steps[0], plan.steps[-1]] if len(plan.steps) > 1 else [plan.steps[0]]
        prod_rows = {k: max(float(t["rows"] or 0), 1.0) for k, t in self.profile["tables"].items()}
        res = {"plan": {"fraction": plan.fraction, "steps": steps}, "base": {}, "with": {}, "build_s": {},
               "bytes": {}, "digest": {}, "twin_bytes": 0, "ex_base": {}, "ex_with": {}}
        for si, rows in enumerate(steps):
            tw = self.builder.build(rows, f"t{si}")
            if si == 0:
                res["twin_bytes"] = tw.bytes
            name = self.builder.clone(tw.dbname, f"{self.prefix}_w{si}")
            conn = connect(self.builder.db_dsn(name), autocommit=True, app="lockcast-tune")
            frac = min((rows[t] / prod_rows[t]) for t in touched if t in rows) if touched else 1.0
            self._session(conn, frac)
            conn.execute("ANALYZE")
            for i, sql in enumerate(workload):
                tt, dg = _timed(conn, sql, self.reps, _is_dml(sql))
                res["base"][(si, i)] = tt
                res["ex_base"][(si, i)] = examined(conn, sql)
                if si == 0:
                    res["digest"][i] = dg
            for c in cands:
                t0 = time.perf_counter()
                conn.execute(c.ddl())
                res["build_s"][(si, c.name)] = time.perf_counter() - t0
                if si == 0:
                    res["bytes"][c.name] = conn.execute("SELECT pg_relation_size(%s::regclass)", (q(c.name),)).fetchone()[0]
                for i, sql in enumerate(workload):
                    if c.table not in uses.get(i, {}):
                        continue
                    tt, dg = _timed(conn, sql, self.reps, _is_dml(sql))
                    res["with"][(si, c.name, i)] = (tt, dg)
                    res["ex_with"][(si, c.name, i)] = examined(conn, sql)
                conn.execute(f"DROP INDEX {q(c.name)}")
            conn.close()
            self.builder.drop(name)
        res["rows"] = steps
        res["touched"] = touched
        return res

    def extrapolate(self, res, uses, i, t_big, t_small, ex_big=None, ex_small=None):
        """Production time from two twin sizes: t ~ rows^e on the statement's largest table.
        v6: when the executor's examined-row counts are known at both sizes, e comes from them (deterministic)
        instead of from millisecond timings, whose fixed overhead flattens e and under-forecasts scans."""
        tabs = list(uses.get(i, {}))
        if not tabs:
            return t_big
        main = max(tabs, key=lambda t: float(self.profile["tables"][t]["rows"] or 0))
        R = max(float(self.profile["tables"][main]["rows"] or 1), 1)
        r0 = res["rows"][0].get(main, R)
        r1 = res["rows"][-1].get(main, r0)
        if r0 <= 0:
            return t_big
        if ex_big is not None and ex_small is not None and r1 < r0 and ex_big > 0 and ex_small > 0:
            e = math.log(max(ex_big, 1.0) / max(ex_small, 1.0)) / math.log(r0 / r1)
            e = min(max(e, 0.0), 1.2)
        elif t_small is None or r1 >= r0 or t_small <= 0:
            e = 1.0
        else:
            e = math.log(max(t_big, 1e-6) / max(t_small, 1e-6)) / math.log(r0 / r1)
            e = min(max(e, 0.0), 1.2)
        return t_big * (R / r0) ** e

    def choose(self, workload, cands, uses, res):
        two = len(res["rows"]) > 1
        prod_base = {}
        for i in range(len(workload)):
            prod_base[i] = self.extrapolate(res, uses, i, res["base"][(0, i)], res["base"].get((1, i)) if two else None,
                                            res["ex_base"].get((0, i)), res["ex_base"].get((1, i)) if two else None)
        prod_with = {}
        for c in cands:
            for i in range(len(workload)):
                if (0, c.name, i) in res["with"]:
                    tb = res["with"][(0, c.name, i)][0]
                    ts = res["with"][(1, c.name, i)][0] if two and (1, c.name, i) in res["with"] else None
                    prod_with[(c.name, i)] = self.extrapolate(res, uses, i, tb, ts, res["ex_with"].get((0, c.name, i)),
                                                              res["ex_with"].get((1, c.name, i)) if two else None)
        chosen: list[Candidate] = []
        best = dict(prod_base)
        while True:
            top, gain_top, newbest = None, 0.0, None
            for c in cands:
                if c in chosen:
                    continue
                g, nb = 0.0, dict(best)
                for i in range(len(workload)):
                    t = prod_with.get((c.name, i))
                    if t is None:
                        continue
                    if t < nb[i] and (prod_base[i] - t) >= max(MIN_GAIN_FRACTION * prod_base[i], MIN_GAIN_S):
                        g += nb[i] - t
                        nb[i] = t
                # prefer smaller indexes on ties: gain per GB as a soft tie-break
                size = res["bytes"].get(c.name, 0) / max(res["plan"]["fraction"], 1e-6)
                score = g - 1e-12 * size
                if g > 0 and (top is None or score > gain_top):
                    top, gain_top, newbest = c, score, nb
            if top is None:
                break
            chosen.append(top)
            best = newbest
        # backward pass: drop indexes that later picks made redundant (no statement loses a meaningful gain)
        def best_of(sel):
            b = dict(prod_base)
            for c in sel:
                for i in range(len(workload)):
                    t = prod_with.get((c.name, i))
                    if t is not None and t < b[i] and (prod_base[i] - t) >= max(MIN_GAIN_FRACTION * prod_base[i], MIN_GAIN_S):
                        b[i] = t
            return b
        changed = True
        while changed:
            changed = False
            for c in sorted(chosen, key=lambda c: -res["bytes"].get(c.name, 0)):
                rest = [x for x in chosen if x is not c]
                b2 = best_of(rest)
                loss = sum(b2[i] - best[i] for i in best)
                if all(b2[i] - best[i] < max(0.10 * best[i], MIN_GAIN_S) for i in best) and loss < MIN_GAIN_S:
                    chosen, best, changed = rest, b2, True
                    break
        return chosen, prod_base, prod_with, best

    def verify(self, workload, chosen, uses, res, prod_base):
        """Build the chosen set together on the largest twin; check timings, results, and schema diff."""
        rows = res["rows"][0]
        tw = self.builder.build(rows, "t0")
        name = self.builder.clone(tw.dbname, f"{self.prefix}_v")
        conn = connect(self.builder.db_dsn(name), autocommit=True, app="lockcast-tune")
        prod_rows = {k: max(float(t["rows"] or 0), 1.0) for k, t in self.profile["tables"].items()}
        touched = res["touched"]
        frac = min((rows[t] / prod_rows[t]) for t in touched if t in rows) if touched else 1.0
        self._session(conn, frac)
        conn.execute("ANALYZE")
        fp0 = schema_fingerprint(conn)
        for c in chosen:
            conn.execute(c.ddl())
        fp1 = schema_fingerprint(conn)
        diff = diff_fingerprints(fp0, fp1)
        names = {c.name for c in chosen}
        unexpected = [d for d in diff if not any(n in d for n in names)]
        out = {"schema_diff": diff, "unexpected_schema_changes": unexpected, "statements": []}
        for i, sql in enumerate(workload):
            tt, dg = _timed(conn, sql, self.reps, _is_dml(sql))
            base_twin = res["base"][(0, i)]
            same = dg == res["digest"][i]
            slower = tt > base_twin * (1 + REGRESS_FRACTION) and (tt - base_twin) > REGRESS_S * frac
            out["statements"].append({"i": i, "twin_before_s": base_twin, "twin_after_s": tt, "results_identical": same,
                                      "regressed": slower})
        conn.close()
        self.builder.drop(name)
        out["ok"] = not unexpected and all(s["results_identical"] and not s["regressed"] for s in out["statements"])
        return out

    def ddl_cost(self, c: Candidate):
        """lockcast's own forecast of the index build, measured on the twin ladder:
        (1) the plain CREATE INDEX (its write stall and build time), (2) the CREATE INDEX CONCURRENTLY
        that the plan runs (its stall and run time)."""
        from .engine import Engine, Options, Policy

        def one(sql, tx, fix):
            opt = Options(tx_mode=tx, keep=True, prefix=self.prefix + "_ddl", fix=fix, budget_fraction=0.05,
                          repeats=3, policy=Policy(), probe_dsn=self.probe_dsn, probe_all=True)
            rep = Engine(self.profile, self.twin_dsn, opt).check([(f"tune/{c.name}.sql", sql + ";\n")])
            return rep, rep.files[0]

        rep, fr = one(c.ddl(), "file", False)
        ep = max(fr.episodes, key=lambda e: e.seconds, default=None)
        st = fr.statements[0] if fr.statements else None
        rep2, fr2 = one(c.ddl(concurrently=True), "statement", False)
        ep2 = max(fr2.episodes, key=lambda e: e.seconds, default=None)
        cic_total, cic_lo, cic_hi = (fr2.total_seconds, sum(x.lo for x in fr2.statements) if fr2.statements else None,
                                     sum(x.hi for x in fr2.statements) if fr2.statements else None)
        probe = (st.probe or None) if st else None
        if probe and not probe.get("timed_out"):
            # v8: a concurrent build reads the table twice and waits for snapshots; dev-calibrated ratio to the probe
            from .calib import params as _cp
            rc = (((_cp() or {}).get("probe") or {}).get("ratio") or {}).get("cic")
            if rc:
                cic_total = probe["probe_s"] * float(rc)
                cic_lo, cic_hi = cic_total * 0.72, cic_total * 1.39
        return {
            "plain_verdict": fr.verdict, "plain_stall_s": fr.worst_seconds,
            "plain_stall_lo": ep.lo if ep else None, "plain_stall_hi": ep.hi if ep else None,
            "build_s": st.seconds if st else None, "build_lo": st.lo if st else None, "build_hi": st.hi if st else None,
            "cic_verdict": fr2.verdict, "cic_error": fr2.error, "cic_stall_s": fr2.worst_seconds,
            "cic_total_s": cic_total, "cic_lo": cic_lo, "cic_hi": cic_hi, "probe": probe,
            "cic_stall_hi": ep2.hi if ep2 else None,
            "twin_share": max(rep.twin["share_of_production"] or 0, rep2.twin["share_of_production"] or 0),
        }


    def _apply_fillfactor(self, chosen, wl, res) -> None:
        """v0.10.6 WAFF: build packed (fillfactor 100) when the watched table is not written and the workload does
        not write a stored column. Forecast bytes scale by default_ff / 100 (page fill), labelled in the log."""
        from . import fillfactor as FF
        stmts = [getattr(s, "sql", s) for s in wl]
        for c in chosen:
            am = getattr(c, "am", "btree") or "btree"
            ff = FF.decide(c.table, am, c.keys, c.include, c.where, stmts, FF.watched_rate(self.profile, c.table),
                           assume_cold=getattr(self, "ff_assume_cold", False))
            if ff:
                c.ff = ff
                k = FF.DEFAULT_FF.get(am, 90) / ff
                sb = res.setdefault("sub_bytes", {})
                base = sb.get(c.name, (res["bytes"].get(c.name) or 0) / max(res["plan"]["fraction"], 1e-6))
                sb[c.name] = base * k
                self.log(f"tune: {c.name} fillfactor={ff} (table not written in watch window or workload)")

    def _price_substitutes(self, chosen, uses, res, wl) -> None:
        """v0.10.5: price hash/BRIN stand-ins from measured bytes per row × production rows (M5c)."""
        from .amsub import eligible_forms, bytes_at_production, within, MIN_TWIN_ROWS
        from .pgconn import connect, scalar
        if not chosen or not res.get("rows"):
            return
        rows = res["rows"][0]
        tw = self.builder.build(rows, "t0")
        conn = connect(self.builder.db_dsn(tw.dbname), autocommit=True, app="lockcast-amsub")
        try:
            frac = res["plan"]["fraction"]
            for c in chosen:
                tab = c.table
                tu = [uses[i][tab] for i in range(len(wl)) if tab in (uses.get(i) or {})]
                col = next((x for x in (self.profile["tables"].get(tab) or {}).get("columns") or []
                            if x["name"] == c.keys[0]), None) if c.keys else None
                forms = eligible_forms(c, tu, (col or {}).get("stats"))
                if not forms:
                    continue
                want = int(rows.get(tab) or 0)
                got = int(conn.execute(f"SELECT count(*) FROM {tab}").fetchone()[0])
                if want < MIN_TWIN_ROWS or not within(got, want):
                    continue
                prod_n = int(self.profile["tables"][tab]["rows"] or 0)
                btree_prod = (res["bytes"].get(c.name) or 0) / max(frac, 1e-6)
                best_form, best_price, best_twin = None, btree_prod, None
                for form in forms:
                    nn = c.name + "_lcsub"
                    w = f" WHERE {c.where}" if c.where else ""
                    try:
                        conn.execute(f"CREATE INDEX {q(nn)} ON {tab} USING {form} ({c.keys[0]}){w}")
                        sb = int(scalar(conn, "SELECT pg_relation_size(%s::regclass)", (nn,)))
                    except Exception as exc:
                        self.log(f"tune: could not measure {form} for {c.name}: {exc}")
                        try:
                            conn.execute(f"DROP INDEX IF EXISTS {q(nn)}")
                        except Exception:
                            pass
                        continue
                    conn.execute(f"DROP INDEX {q(nn)}")
                    priced = bytes_at_production(sb, got, prod_n)
                    if priced < best_price:
                        best_form, best_price, best_twin = form, priced, sb
                if best_form:
                    c.am = best_form
                    res.setdefault("sub_bytes", {})[c.name] = best_price
                    res.setdefault("sub_form", {})[c.name] = best_form
                    res.setdefault("sub_twin_bytes", {})[c.name] = best_twin
                    self.log(f"tune: {c.name} USING {best_form}: measured-row price {best_price:.0f} bytes "
                             f"(btree extrapolation was {btree_prod:.0f})")
        finally:
            conn.close()

    def run(self, workload_text: str) -> dict:
        try:
            return self._run(workload_text)
        finally:
            for n in (f"{self.prefix}_w0", f"{self.prefix}_w1", f"{self.prefix}_v"):
                try:
                    self.builder.drop(n)
                except Exception:
                    pass

    def _run(self, workload_text: str) -> dict:
        t0 = time.time()
        wl = parse_workload(workload_text)
        cands, uses = candidates(self.profile, wl)
        self.log(f"tune: {len(wl)} statements, {len(cands)} candidates")
        res = self.measure_all(wl, cands, uses)
        chosen, prod_base, prod_with, best = self.choose(wl, cands, uses, res)
        self.log(f"tune: chose {[c.name for c in chosen]}")
        if chosen:
            self._price_substitutes(chosen, uses, res, wl)
            self._apply_fillfactor(chosen, wl, res)
        ver = self.verify(wl, chosen, uses, res, prod_base) if chosen else {"ok": True, "statements": []}
        # drop suggestions that the joint check blames, one at a time
        result_flags = []
        while chosen and not ver["ok"]:
            bad = [s["i"] for s in ver["statements"] if s["regressed"] or not s["results_identical"]]
            victim = next((c for c in reversed(chosen) if any(i in uses and c.table in uses[i] for i in bad)), chosen[-1])
            result_flags += [{"i": s["i"], "dropped": victim.name} for s in ver["statements"] if not s["results_identical"]]
            chosen.remove(victim)
            self.log(f"tune: dropped {victim.name} after joint verification")
            ver = self.verify(wl, chosen, uses, res, prod_base) if chosen else {"ok": True, "statements": []}
        sugg, withheld = [], []
        plan_lines = ["-- lockcast tune: zero-downtime apply plan. Run outside a transaction.",
                      "-- Each index is built with CREATE INDEX CONCURRENTLY IF NOT EXISTS, so running the plan again",
                      "-- keeps an index that is already built. A failed build can leave an INVALID index: the plan then",
                      "-- stops with an error; use the separate failure cleanup at the end of this file.", ""]
        cleanup_targets = []
        for c in chosen:
            cost = self.ddl_cost(c)
            served = sorted(i for i in range(len(wl)) if (c.name, i) in prod_with and prod_with[(c.name, i)] <= best[i] + 1e-12)
            rec = {"name": c.name, "table": c.table, "ddl": c.ddl(concurrently=True), "keys": c.keys, "where": c.where,
                   "derived_from": sorted(c.sources), "serves": served,
                   "twin_index_bytes": res["bytes"].get(c.name),
                   "access_method": getattr(c, "am", "btree") or "btree",
                   "forecast_index_bytes": res.get("sub_bytes", {}).get(c.name,
                       (res["bytes"].get(c.name) or 0) / max(res["plan"]["fraction"], 1e-6)),
                   "twin_measurements": {str(i): {"twin_before_s": res["base"][(0, i)],
                                                  "twin_after_s": res["with"][(0, c.name, i)][0],
                                                  "prod_before_s": prod_base[i], "prod_after_s": prod_with[(c.name, i)]}
                                         for i in served},
                   "cost": cost,
                   "verification": {"joint_twin_check_ok": bool(ver.get("ok")),
                                    "schema_diff_only_new_indexes": not ver.get("unexpected_schema_changes"),
                                    "results_identical": all(x["results_identical"] for x in ver.get("statements", [])),
                                    "no_regression": not any(x["regressed"] for x in ver.get("statements", [])),
                                    "cic_runs_clean_on_twin": cost.get("cic_error") in (None, "") and cost.get("cic_verdict") != "fails",
                                    "apply_step_safe": cost.get("cic_verdict") == "safe"}}
            rec["verified"] = all(rec["verification"].values())
            if not rec["verified"]:
                self.log(f"tune: {c.name} withheld (verification {rec['verification']})")
                withheld.append(rec)
                continue
            sugg.append(rec)
            plan_lines += [f"-- {c.name}: serves statements {served}; plain build would block writes ~{cost['plain_stall_s']:.2f}s; "
                           f"concurrent build ~{(cost.get('cic_total_s') or 0):.1f}s",
                           "SET lock_timeout = '0';",
                           _cleanup.with_if_not_exists(c.ddl(concurrently=True)) + ";"]
            tgt = _cleanup.build_target(c.ddl(concurrently=True))
            if tgt:
                cleanup_targets.append(tgt)
                plan_lines += [_cleanup.guard_sql(tgt) + ";"]
            plan_lines += [""]
        plan_lines += _cleanup.cleanup_section(cleanup_targets)
        return {"workload": wl, "candidates": [{"name": c.name, "ddl": c.ddl(), "from": sorted(c.sources)} for c in cands],
                "suggestions": sugg, "withheld": withheld, "verification": ver, "plan_sql": "\n".join(plan_lines),
                "result_flags": result_flags + [{"i": x["i"], "final": True} for x in ver.get("statements", [])
                                                if not x.get("results_identical", True)],
                "result_digest": "tie-aware (v6)",
                "forecast": {"prod_before_s": prod_base, "prod_after_s": best},
                "twin": {"fraction": res["plan"]["fraction"], "bytes": res["twin_bytes"],
                         "share": res["twin_bytes"] / max(self.profile["database_bytes"], 1)},
                "elapsed_s": round(time.time() - t0, 1)}
