"""Safe rewrites, generated from the syntax tree and then proven on the twin.

A rewrite is only offered as "verified" after lockcast has run it on the twin and found that

  * it finishes without error,
  * the schema it leaves is identical to what the original migration leaves,
  * the data it leaves is identical (for backfills), and
  * its forecast stall is inside the budget.

Which statements get rewritten is decided by what was measured, not by pattern alone: an
``ADD COLUMN ... DEFAULT`` is only split up if the twin showed it rewriting the table.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field

from pglast import ast, parse_sql
from pglast.enums import AlterTableType, BoolExprType, ConstrType, DropBehavior, ObjectType, ReindexObjectType
from pglast.stream import RawStream

from . import cleanup as _cleanup
from .sqlsplit import Statement, quote_ident

BATCH_ROWS = 10_000
# v10.3 pause: a batched loop with no pause is one continuous row-lock stall.
# review: a pause must be >= 0.1 s to give queued writers slack (10 ms did nothing). Kept a module constant.
BATCH_PAUSE_S = 0.1

def _unquote_sql_str(s: str) -> str:
    s = (s or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        q = s[0]
        return s[1:-1].replace(q + q, q)
    return s


def _split_sql_args(s: str) -> list[str]:
    if not s or not s.strip():
        return []
    args, buf, depth, quote = [], [], 0, None
    i = 0
    while i < len(s):
        c = s[i]
        if quote:
            buf.append(c)
            if c == quote:
                if i + 1 < len(s) and s[i + 1] == quote:
                    buf.append(s[i + 1])
                    i += 1
                else:
                    quote = None
        elif c in ("'", '"'):
            quote = c
            buf.append(c)
        elif c == "(":
            depth += 1
            buf.append(c)
        elif c == ")":
            depth = max(0, depth - 1)
            buf.append(c)
        elif c == "," and depth == 0:
            args.append("".join(buf).strip())
            buf = []
        else:
            buf.append(c)
        i += 1
    if buf:
        args.append("".join(buf).strip())
    return args


def _format_sql(fmt: str, args: list[str]) -> str:
    out: list[str] = []
    i = 0
    ai = 0
    while i < len(fmt):
        if fmt[i] == "%" and i + 1 < len(fmt) and fmt[i + 1] in "IsL%":
            typ = fmt[i + 1]
            if typ == "%":
                out.append("%")
            else:
                if ai >= len(args):
                    return ""
                val = _unquote_sql_str(args[ai])
                ai += 1
                out.append(quote_ident(val) if typ == "I" else val)
            i += 2
            continue
        out.append(fmt[i])
        i += 1
    return "".join(out)


_EXEC_FORMAT = re.compile(
    r"EXECUTE\s+format\s*\(\s*'((?:[^']|'')*)'\s*(?:,\s*(.*?))?\s*\)\s*;",
    re.I | re.S,
)
_EXEC_PLAIN = re.compile(r"EXECUTE\s+'((?:[^']|'')*)'\s*;", re.I | re.S)


def extract_dynamic_sql(sql: str) -> list[str]:
    """Pull SQL strings out of EXECUTE format(...) / EXECUTE '...' in a DO or function body."""
    found: list[str] = []
    for m in _EXEC_FORMAT.finditer(sql or ""):
        fmt = m.group(1).replace("''", "'")
        got = _format_sql(fmt, _split_sql_args(m.group(2) or ""))
        if got:
            found.append(got.rstrip(";").strip())
    if found:
        return found
    for m in _EXEC_PLAIN.finditer(sql or ""):
        found.append(m.group(1).replace("''", "'").rstrip(";").strip())
    return found


_FUNC_HDR = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([\w.\"]+)\s*\(([^)]*)\)", re.I)
_CALL = re.compile(r"^\s*SELECT\s+([\w.\"]+)\s*\((.*)\)\s*$", re.I | re.S)
_BODY = re.compile(r"\$(\w*)\$(.*?)\$\1\$", re.S)


def _fname(s: str) -> str:
    return s.replace('"', "").split(".")[-1].lower()


def inline_calls(statements: list[Statement]) -> list[Statement]:
    """v5: replace ``SELECT f('lit', ...)`` of a function created earlier in the same file whose body is
    only ``EXECUTE format(...)`` statements with the SQL it runs, so the ordinary rewrites apply.
    The CREATE FUNCTION itself is kept (the schema still has it)."""
    from .sqlsplit import split_statements
    funcs: dict[str, tuple[list[str], str]] = {}
    out: list[Statement] = []
    for st in statements:
        m = _FUNC_HDR.match(st.sql.strip())
        if m:
            params = [p.strip().split()[0].lower() for p in m.group(2).split(",") if p.strip()]
            b = _BODY.search(st.sql)
            if b:
                funcs[_fname(m.group(1))] = (params, b.group(2))
        c = _CALL.match(st.sql or "")
        if c and _fname(c.group(1)) in funcs and not st.tx:
            params, body = funcs[_fname(c.group(1))]
            args = _split_sql_args(c.group(2))
            if len(args) == len(params) and all(a.strip().startswith("'") for a in args):
                mapping = {p: a.strip() for p, a in zip(params, args)}
                inl: list[str] = []
                ok = True
                for m2 in _EXEC_FORMAT.finditer(body):
                    fargs = []
                    for x in _split_sql_args(m2.group(2) or ""):
                        x = x.strip()
                        if x.lower() in mapping:
                            fargs.append(mapping[x.lower()])
                        elif x.startswith("'"):
                            fargs.append(x)
                        else:
                            ok = False
                    got = _format_sql(m2.group(1).replace("''", "'"), fargs) if ok else ""
                    if not got:
                        ok = False
                        break
                    inl.append(got.rstrip(";").strip())
                rest = _EXEC_FORMAT.sub("", body)
                rest = re.sub(r"\b(BEGIN|END)\b|;|\s", "", rest, flags=re.I)
                if ok and inl and not rest:
                    new = split_statements(";\n".join(inl) + ";\n")
                    if new and all(n.node is not None and not n.tx for n in new):
                        for n in new:
                            n.index, n.line = st.index, st.line
                        out.extend(new)
                        continue
        out.append(st)
    return out


_PER_CALL = re.compile(r"\b(now|clock_timestamp|statement_timestamp|transaction_timestamp|current_timestamp|"
                       r"localtimestamp|current_date|current_time|localtime|timeofday|random|gen_random_uuid|"
                       r"uuid_generate_v\d\w*|nextval)\b", re.I)


_RESTORE_TIMEOUT = "-- lockcast: restore lock_timeout"


def lock_timeout_for(budget_s: float | None) -> str:
    """lock_timeout for a rewrite: half the stall budget, between 100 ms and 2 s.

    While the migration waits for its lock, conflicting queries queue behind it, so the wait
    counts against the budget too; the other half is left for the time the lock is held.
    When the policy uses the traffic rule (no fixed max_block_s), the frozen default
    budget of 1.0 production second is used.
    """
    if budget_s is None or budget_s <= 0:
        budget_s = 1.0
    ms = int(round(min(max(budget_s / 2.0, 0.1), 2.0) * 1000))
    return f"{ms // 1000}s" if ms % 1000 == 0 else f"{ms}ms"


@dataclass
class Step:
    sql: str
    why: str = ""


@dataclass
class Rewrite:
    steps: list[Step] = field(default_factory=list)
    changed: bool = False
    notes: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)       # hazards with no automatic rewrite
    volatile_columns: list[str] = field(default_factory=list)   # values differ run to run by design
    cleanups: list[dict] = field(default_factory=list)    # what a failed concurrent build could leave behind

    def cleanup_sql(self) -> str:
        """The failure cleanup as runnable SQL (the generated file carries it commented out)."""
        return _cleanup.cleanup_script(self.cleanups)

    def sql(self, lock_timeout: str = "2s") -> str:
        lines = ["-- lockcast: no-transaction",
                 "-- Generated by lockcast. Each statement commits on its own; run it with your migration",
                 "-- tool's \"no transaction\" option. If a step fails, earlier steps stay applied.",
                 "-- ACCESS EXCLUSIVE steps are retried on lock_timeout.",
                 f"SET lock_timeout = '{lock_timeout}';", ""]
        steps = list(self.steps)
        while steps and steps[-1].sql == _RESTORE_TIMEOUT:     # nothing left to protect
            steps.pop()
        for st in steps:
            if st.why:
                lines.append(f"-- {st.why}")
            text = f"SET lock_timeout = '{lock_timeout}'" if st.sql == _RESTORE_TIMEOUT else st.sql
            text = retry_wrap(text, lock_timeout)
            lines.append(text.rstrip().rstrip(";") + ";")
            lines.append("")
        tail = _cleanup.cleanup_section(self.cleanups)
        if tail:
            lines.extend(tail + [""])
        return "\n".join(lines).rstrip() + "\n"



_RETRYABLE = re.compile(
    r"(?is)^(ALTER\s+TABLE|REINDEX(?!\s+.*CONCURRENTLY)|CLUSTER|CREATE\s+(?:UNIQUE\s+)?INDEX(?!\s+CONCURRENTLY)|"
    r"DROP\s+TABLE|TRUNCATE|VACUUM\s+FULL)"
)


def sql_for_twin(sql: str) -> str:
    """Run lockcast's own batched rewrite on the twin without paying for pg_sleep; measure with the pause at zero; the model adds production pauses. Only the `_lc_step` loop is
    rewritten; a user's own pg_sleep is left alone."""
    if not sql or "_lc_step" not in sql:
        return sql
    return re.sub(r"\s*PERFORM\s+pg_sleep\s*\(\s*[0-9]*\.?[0-9]+\s*\)\s*;", "\n    ", sql, flags=re.I)


def retry_wrap(sql: str, lock_timeout: str, tries: int = 8) -> str:
    """Retry an ACCESS EXCLUSIVE statement when lock_timeout fires. Not used for CONCURRENTLY."""
    body = sql.strip().rstrip(";")
    if not body or "CONCURRENTLY" in body.upper() or body.upper().startswith("SET ") or body.upper().startswith("DO "):
        return sql
    if not _RETRYABLE.match(body):
        return sql
    return (
        "DO $lockcast_retry$\n"
        "DECLARE _n int := 0;\n"
        "BEGIN\n"
        "  LOOP\n"
        "    BEGIN\n"
        f"      EXECUTE format('SET lock_timeout = %L', '{lock_timeout}');\n"
        f"      EXECUTE $lockcast_stmt${body}$lockcast_stmt$;\n"
        "      EXIT;\n"
        "    EXCEPTION WHEN lock_not_available THEN\n"
        "      _n := _n + 1;\n"
        f"      IF _n >= {tries} THEN RAISE; END IF;\n"
        "      PERFORM pg_sleep(0.25);\n"
        "    END;\n"
        "  END LOOP;\n"
        "END\n"
        "$lockcast_retry$"
    )


def _deparse(node) -> str:

    return RawStream()(node)


def _key_of(tables: dict, rv, new_tables: set[str]) -> str | None:
    if rv is None:
        return None
    if rv.schemaname:
        return f"{rv.schemaname}.{rv.relname}"
    if f"public.{rv.relname}" in tables or f"public.{rv.relname}" in new_tables:
        return f"public.{rv.relname}"
    hits = [k for k, t in tables.items() if t["name"] == rv.relname]
    return hits[0] if len(hits) == 1 else f"public.{rv.relname}"


def _rel_sql(rv) -> str:
    parts = [p for p in (rv.schemaname, rv.relname) if p]
    return ".".join(quote_ident(p) for p in parts)


def _partitioned(t: dict | None) -> bool:
    """A partitioned parent: Postgres has no CONCURRENTLY index build or drop on it, and no
    NOT VALID foreign key (up to 17). Its partitions are separate tables."""
    return bool(t) and t.get("kind") == "p"


_PARTITIONED_INDEX_NOTE = ("line {line}: {rel} is a partitioned table; Postgres cannot build or drop its index "
                           "CONCURRENTLY. Create the index ON ONLY the parent, build it CONCURRENTLY on each "
                           "partition, then ALTER INDEX ... ATTACH PARTITION each one.")


def _index_on_partitioned(tables: dict, obj) -> str | None:
    """The partitioned table that owns index ``obj`` (a DROP INDEX name list), if the profile knows it."""
    parts = obj if isinstance(obj, (list, tuple)) else (getattr(obj, "items", None) or ())
    names = [n.sval for n in parts if getattr(n, "sval", None) is not None]
    if not names:
        return None
    iname, schema = names[-1], (names[-2] if len(names) > 1 else None)
    for key, t in tables.items():
        if not _partitioned(t) or (schema and t.get("schema") != schema):
            continue
        if any(ix.get("name") == iname for ix in t.get("indexes") or ()):
            return key
    return None


def _col(t: dict | None, name: str) -> dict | None:
    if not t:
        return None
    return next((c for c in t["columns"] if c["name"] == name), None)


def _names(nodes) -> list[str]:
    return [n.sval for n in (nodes or ()) if getattr(n, "sval", None) is not None]


def _int_pk(t: dict | None) -> str | None:
    if not t:
        return None
    for k in t["constraints"]:
        if k["type"] == "p" and len(k["cols"]) == 1:
            c = _col(t, k["cols"][0])
            if c and (c.get("base") or c.get("typname") or "") in ("int2", "int4", "int8"):
                return k["cols"][0]
    return None


def _is_plain_constant(node) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.A_Const):
        return True
    if isinstance(node, ast.TypeCast):
        return _is_plain_constant(node.arg)
    return False


def _learned_name(learned: dict, key: str, contype: str, cols: list[str]) -> str | None:
    """Name Postgres gave an unnamed constraint when the original migration ran on the seed twin."""
    cands = [n for (t, ct, cc), n in learned.items() if t == key and ct == contype and (not cols or list(cc) == cols)]
    return cands[0] if len(cands) == 1 else None


def _batched(dml_sql: str, node, table_sql: str, pk: str, batch: int) -> str | None:
    """Wrap an UPDATE or DELETE in a loop over primary key ranges, committing each batch."""
    if getattr(node, "withClause", None) or getattr(node, "returningList", None):
        return None
    if isinstance(node, ast.UpdateStmt):
        for rt in node.targetList or ():
            if rt.name == pk:
                return None             # the statement changes the key it would be batched on
        if node.fromClause:
            return None
    if isinstance(node, ast.DeleteStmt) and node.usingClause:
        return None
    alias = node.relation.alias.aliasname if node.relation.alias else node.relation.relname
    rng_sql = (f"SELECT 1 WHERE {quote_ident(alias)}.{quote_ident(pk)} >= _lc_lo "
               f"AND {quote_ident(alias)}.{quote_ident(pk)} < _lc_lo + _lc_step")
    rng = parse_sql(rng_sql)[0].stmt.whereClause
    n2 = copy.deepcopy(node)
    if n2.whereClause is not None:
        n2.whereClause = ast.BoolExpr(boolop=BoolExprType.AND_EXPR, args=(n2.whereClause, rng))
    else:
        n2.whereClause = rng
    body = _deparse(n2)
    # pglast 6 prints an extra pair of parentheses around the generated
    # upper bound. Normalize only our complete range at the end of the SQL.
    # The original assignments and predicate may contain similar literals.
    end = ")" if node.whereClause is not None else ""
    suffix = _deparse(rng) + end
    upper = " < (_lc_lo + _lc_step)" + end
    if suffix.endswith(upper) and body.endswith(suffix):
        body = body.removesuffix(upper) + " < _lc_lo + _lc_step" + end
    return (
        "DO $lockcast$\n"
        "DECLARE\n"
        f"  _lc_lo bigint;\n  _lc_hi bigint;\n  _lc_step bigint := {batch};\n"
        "BEGIN\n"
        f"  SELECT min({quote_ident(pk)}), max({quote_ident(pk)}) INTO _lc_lo, _lc_hi FROM {table_sql};\n"
        "  WHILE _lc_lo <= _lc_hi LOOP\n"
        f"    {body};\n"
        "    COMMIT;\n"
        f"    PERFORM pg_sleep({BATCH_PAUSE_S});\n"
        "    _lc_lo := _lc_lo + _lc_step;\n"
        "  END LOOP;\n"
        "END\n"
        "$lockcast$"
    )


def propose(statements: list[Statement], forecasts: list, profile: dict, learned: dict | None = None,
            pg_version: int = 160000, batch: int = BATCH_ROWS, dml_tables: set[str] | None = None) -> Rewrite:
    """Build the safe version of a migration.

    ``forecasts`` are the per-statement measurements of the original (to know what rewrote a
    table). ``dml_tables`` are tables whose UPDATE/DELETE stalls were over budget; only their
    backfills are batched.
    """
    tables = profile["tables"]
    learned = learned or {}
    statements = inline_calls(statements)
    rw = Rewrite()
    new_tables: set[str] = set()
    fc_by_index = {f.index: f for f in forecasts}
    dml_tables = dml_tables if dml_tables is not None else set(tables)
    nn_counter = 0

    def keep(st: Statement):
        rw.steps.append(Step(st.sql))

    def not_null_dance(rel_sql: str, col: str, why: str):
        nonlocal nn_counter
        nn_counter += 1
        cname = f"lockcast_nn_{col}"[:60]
        q = quote_ident
        rw.steps.append(Step(f"ALTER TABLE {rel_sql} ADD CONSTRAINT {q(cname)} CHECK ({q(col)} IS NOT NULL) NOT VALID",
                             why))
        rw.steps.append(Step(f"ALTER TABLE {rel_sql} VALIDATE CONSTRAINT {q(cname)}",
                             "the scan runs under SHARE UPDATE EXCLUSIVE: reads and writes continue"))
        rw.steps.append(Step(f"ALTER TABLE {rel_sql} ALTER COLUMN {q(col)} SET NOT NULL",
                             "Postgres sees the validated check and skips its own scan"))
        rw.steps.append(Step(f"ALTER TABLE {rel_sql} DROP CONSTRAINT {q(cname)}"))

    def concurrent_index(sql: str, why: str):
        rw.steps.append(Step("SET lock_timeout = 0", "a concurrent build waits for old transactions instead of failing"))
        # No DROP here: a name says nothing about whether an index is valid, and dropping by name on a
        # rerun could remove an index an earlier run built. Reruns skip an index that exists
        # (IF NOT EXISTS); after a failed build the guard stops the script and points at the
        # separate failure cleanup at the end of the file, which drops only what Postgres marks invalid.
        sql = _cleanup.with_if_not_exists(sql)
        target = _cleanup.build_target(sql)
        if target:
            rw.cleanups.append(target)
        why2 = (why + "; " if why else "") + "safe to rerun: an index with this name that already exists is kept"
        rw.steps.append(Step(sql, why2 if target and target["kind"] == "create" else why))
        guard = _cleanup.guard_sql(target) if target else None
        if guard:
            rw.steps.append(Step(guard, "stops here if that index is left INVALID by an earlier failed build "
                                        "(see the failure cleanup at the end of this file)"))
        # back to the file's timeout (not RESET, which would leave the next ACCESS EXCLUSIVE
        # step with the server default, usually no timeout at all)
        rw.steps.append(Step(_RESTORE_TIMEOUT))

    for st in statements:
        node = st.node
        fc = fc_by_index.get(st.index)
        if st.tx:
            rw.changed = True           # explicit BEGIN/COMMIT are dropped: every step commits on its own
            continue
        if node is None:
            keep(st)
            continue

        if isinstance(node, (ast.CreateStmt, ast.CreateTableAsStmt)):
            rv = node.relation if isinstance(node, ast.CreateStmt) else node.into.rel
            k = _key_of(tables, rv, new_tables)
            if k:
                new_tables.add(k)
            keep(st)
            continue

        if isinstance(node, ast.IndexStmt):
            k = _key_of(tables, node.relation, new_tables)
            if node.concurrent or k in new_tables or k not in tables:
                keep(st)
                continue
            if _partitioned(tables.get(k)):
                rw.manual.append(_PARTITIONED_INDEX_NOTE.format(line=st.line, rel=k))
                keep(st)
                continue
            n2 = copy.deepcopy(node)
            n2.concurrent = True
            concurrent_index(_deparse(n2), "built without blocking writes")
            rw.changed = True
            continue

        if isinstance(node, ast.DropStmt) and node.removeType == ObjectType.OBJECT_INDEX and not node.concurrent:
            on_parent = _index_on_partitioned(tables, node.objects[0]) if len(node.objects) == 1 else None
            if on_parent:
                rw.manual.append(_PARTITIONED_INDEX_NOTE.format(line=st.line, rel=on_parent))
                keep(st)
            elif len(node.objects) == 1 and node.behavior == DropBehavior.DROP_RESTRICT:
                n2 = copy.deepcopy(node)
                n2.concurrent = True
                rw.steps.append(Step(_deparse(n2), "does not take ACCESS EXCLUSIVE on the table"))
                rw.changed = True
            else:
                keep(st)
            continue

        if isinstance(node, ast.ReindexStmt):
            has_conc = any(getattr(p, "defname", "") == "concurrently" for p in (node.params or ()))
            if not has_conc and pg_version >= 120000 and node.kind in (
                    ReindexObjectType.REINDEX_OBJECT_INDEX, ReindexObjectType.REINDEX_OBJECT_TABLE):
                what = "INDEX" if node.kind == ReindexObjectType.REINDEX_OBJECT_INDEX else "TABLE"
                rsql = f"REINDEX {what} CONCURRENTLY {_rel_sql(node.relation)}"
                rw.steps.append(Step(rsql, "rebuilds beside the old index; reads and writes continue"))
                tgt = _cleanup.build_target(rsql)
                if tgt:
                    rw.cleanups.append(tgt)
                rw.changed = True
            else:
                keep(st)
            continue

        if isinstance(node, ast.RefreshMatViewStmt):
            k = _key_of(tables, node.relation, new_tables)
            t = tables.get(k)
            usable = t and any(ix["unique"] and not ix["partial"] and not ix["has_expr"] for ix in t["indexes"])
            if not node.concurrent and not node.skipData and usable:
                n2 = copy.deepcopy(node)
                n2.concurrent = True
                rw.steps.append(Step(_deparse(n2), "readers keep seeing the old contents while the new ones are computed"))
                rw.changed = True
            else:
                if not node.concurrent and not node.skipData and t is not None:
                    rw.manual.append(f"line {st.line}: REFRESH MATERIALIZED VIEW locks out readers for the whole refresh; "
                                     "CONCURRENTLY needs a unique index on the view, and it has none.")
                keep(st)
            continue

        if isinstance(node, (ast.UpdateStmt, ast.DeleteStmt)):
            k = _key_of(tables, node.relation, new_tables)
            t = tables.get(k)
            pk = _int_pk(t)
            if k in new_tables or t is None or k not in dml_tables:
                keep(st)
                continue
            body = _batched(st.sql, node, _rel_sql(node.relation), pk, batch) if pk else None
            if body:
                rw.steps.append(Step(body, f"batches of {batch:,} keys, each committed: row locks last milliseconds, "
                                           "and no lock is held across the whole backfill"))
                rw.changed = True
                if isinstance(node, ast.UpdateStmt):
                    for rt in node.targetList or ():
                        if rt.name and _PER_CALL.search(_deparse(rt.val)):
                            # now(), random() and friends give each batch (and each run) its own value
                            rw.volatile_columns.append(f"{k}.{rt.name}")
                            rw.notes.append(f"{rt.name} is set from a function whose value changes between batches; "
                                            "rows of different batches get different values")
            else:
                rw.manual.append(f"line {st.line}: this statement locks every row it changes until it commits; "
                                 "split it into batches by key (no single integer primary key to do it automatically).")
                keep(st)
            continue

        if isinstance(node, ast.AlterTableStmt) and node.objtype == ObjectType.OBJECT_TABLE:
            k = _key_of(tables, node.relation, new_tables)
            t = tables.get(k)
            if k in new_tables or t is None:
                keep(st)
                continue
            rel = _rel_sql(node.relation)
            rewrote = bool(fc and k in (fc.rewrote or []))
            pending: list = []            # commands kept as they are, emitted together

            def flush():
                if pending:
                    n2 = ast.AlterTableStmt(relation=node.relation, cmds=tuple(pending), objtype=node.objtype,
                                            missing_ok=node.missing_ok)
                    rw.steps.append(Step(_deparse(n2)))
                    pending.clear()

            for cmd in node.cmds:
                d = getattr(cmd, "def_", None)
                sub = cmd.subtype
                if sub == AlterTableType.AT_AddConstraint and isinstance(d, ast.Constraint):
                    if d.contype == ConstrType.CONSTR_FOREIGN and not d.skip_validation and _partitioned(t):
                        pending.append(cmd)
                        rw.manual.append(f"line {st.line}: {k} is a partitioned table; Postgres does not allow a NOT VALID "
                                         "foreign key on it, so the check cannot be split. Add the key on each partition "
                                         "NOT VALID, VALIDATE them, then add it to the parent.")
                        continue
                    if d.contype in (ConstrType.CONSTR_FOREIGN, ConstrType.CONSTR_CHECK) and not d.skip_validation:
                        ctype = "f" if d.contype == ConstrType.CONSTR_FOREIGN else "c"
                        cols = _names(d.fk_attrs) if ctype == "f" else []
                        name = d.conname or _learned_name(learned, k, ctype, cols)
                        if not name:
                            pending.append(cmd)
                            rw.manual.append(f"line {st.line}: the constraint is validated while writes wait; add it "
                                             "NOT VALID and VALIDATE it separately (it has no name to do that automatically).")
                            continue
                        flush()
                        d2 = copy.deepcopy(d)
                        d2.conname = name
                        d2.skip_validation = True
                        d2.initially_valid = False
                        c2 = copy.deepcopy(cmd)
                        c2.def_ = d2
                        n2 = ast.AlterTableStmt(relation=node.relation, cmds=(c2,), objtype=node.objtype)
                        rw.steps.append(Step(_deparse(n2), "added without checking existing rows: a moment, not a scan"))
                        rw.steps.append(Step(f"ALTER TABLE {rel} VALIDATE CONSTRAINT {quote_ident(name)}",
                                             "existing rows are checked while reads and writes continue"))
                        rw.changed = True
                        continue
                    if d.contype in (ConstrType.CONSTR_UNIQUE, ConstrType.CONSTR_PRIMARY) and not d.indexname and d.keys \
                            and _partitioned(t):
                        pending.append(cmd)
                        rw.manual.append(_PARTITIONED_INDEX_NOTE.format(line=st.line, rel=k))
                        continue
                    if d.contype in (ConstrType.CONSTR_UNIQUE, ConstrType.CONSTR_PRIMARY) and not d.indexname and d.keys:
                        cols = _names(d.keys)
                        ctype = "p" if d.contype == ConstrType.CONSTR_PRIMARY else "u"
                        name = d.conname or _learned_name(learned, k, ctype, cols)
                        if not name or d.exclusions:
                            pending.append(cmd)
                            continue
                        flush()
                        collist = ", ".join(quote_ident(c) for c in cols)
                        incl = _names(d.including)
                        inc_sql = f" INCLUDE ({', '.join(quote_ident(c) for c in incl)})" if incl else ""
                        nulls = " NULLS NOT DISTINCT" if getattr(d, "nulls_not_distinct", False) else ""
                        concurrent_index(f"CREATE UNIQUE INDEX CONCURRENTLY {quote_ident(name)} ON {rel} ({collist}){inc_sql}{nulls}",
                                         "the index is built without blocking writes")
                        if ctype == "p":
                            for cn in cols:
                                c = _col(t, cn)
                                if c is not None and not c["notnull"]:
                                    not_null_dance(rel, cn, "a primary key needs NOT NULL; prove it without a blocking scan")
                        word = "PRIMARY KEY" if ctype == "p" else "UNIQUE"
                        defer = ""
                        if d.deferrable:
                            defer = " DEFERRABLE" + (" INITIALLY DEFERRED" if d.initdeferred else "")
                        rw.steps.append(Step(f"ALTER TABLE {rel} ADD CONSTRAINT {quote_ident(name)} {word} USING INDEX "
                                             f"{quote_ident(name)}{defer}", "attaching a ready index is a catalog change"))
                        rw.changed = True
                        continue
                    pending.append(cmd)
                    continue
                if sub == AlterTableType.AT_SetNotNull:
                    c = _col(t, cmd.name)
                    if c is not None and c["notnull"]:
                        pending.append(cmd)        # already NOT NULL: nothing is scanned
                        continue
                    if pg_version >= 120000:
                        flush()
                        not_null_dance(rel, cmd.name, "the NOT NULL proof is done by a constraint that can be validated online")
                        rw.changed = True
                        continue
                    pending.append(cmd)
                    continue
                if sub == AlterTableType.AT_AddColumn and isinstance(d, ast.ColumnDef):
                    cons = list(d.constraints or ())
                    default = next((c for c in cons if c.contype == ConstrType.CONSTR_DEFAULT), None)
                    notnull = any(c.contype == ConstrType.CONSTR_NOTNULL for c in cons)
                    special = any(c.contype in (ConstrType.CONSTR_GENERATED, ConstrType.CONSTR_IDENTITY) for c in cons)
                    tname = _deparse(d.typeName) if d.typeName else ""
                    serial = tname.lower() in ("serial", "bigserial", "smallserial", "serial4", "serial8", "serial2")
                    volatile = default is not None and not _is_plain_constant(default.raw_expr) and rewrote
                    ident = next((c for c in cons if c.contype == ConstrType.CONSTR_IDENTITY), None)
                    if ident and _int_pk(t):
                        # ADD IDENTITY rewrites the table. Expand: add a plain column, fill from a
                        # sequence in batches, then attach GENERATED ... AS IDENTITY using the
                        # default sequence name Postgres would have chosen so the fingerprint matches.
                        flush()
                        q = quote_ident
                        colname = d.colname
                        typ = _deparse(d.typeName) if d.typeName else "bigint"
                        gw = getattr(ident, "generated_when", None) or getattr(ident, "generatedWhen", None)
                        when = "BY DEFAULT" if str(gw) in ("d", "D") or str(gw).endswith("DEFAULT") else "ALWAYS"
                        tbl = (k.split(".", 1)[-1] if k else "t")
                        seq = f"{tbl}_{colname}_seq"
                        d2 = copy.deepcopy(d)
                        d2.constraints = tuple(
                            c for c in cons
                            if c.contype not in (ConstrType.CONSTR_IDENTITY, ConstrType.CONSTR_NOTNULL,
                                                 ConstrType.CONSTR_DEFAULT, ConstrType.CONSTR_GENERATED)
                        )
                        c2 = copy.deepcopy(cmd)
                        c2.def_ = d2
                        n2 = ast.AlterTableStmt(relation=node.relation, cmds=(c2,), objtype=node.objtype)
                        rw.steps.append(Step(_deparse(n2), "a nullable column with no identity is a catalog change"))
                        final_seq = seq
                        seq = f"{seq}_lcfill"
                        rw.steps.append(Step(f"CREATE SEQUENCE {q(seq)}",
                                             "temporary sequence for numbering existing rows; the identity "
                                             "sequence itself is created when IDENTITY is attached"))
                        upd = parse_sql(
                            f"UPDATE {rel} SET {q(colname)} = nextval('{seq.replace(chr(39), chr(39)+chr(39))}') "
                            f"WHERE {q(colname)} IS NULL"
                        )[0].stmt
                        body = _batched("", upd, rel, _int_pk(t), batch)
                        if body:
                            rw.steps.append(Step(body, f"existing rows are numbered in batches of {batch:,} keys"))
                        else:
                            rw.steps.append(Step(
                                f"UPDATE {rel} SET {q(colname)} = nextval('{seq}') WHERE {q(colname)} IS NULL",
                                "existing rows are numbered from the sequence"))
                        not_null_dance(rel, colname, "IDENTITY requires NOT NULL; prove it without a blocking rewrite")
                        rw.steps.append(Step(
                            f"ALTER TABLE {rel} ALTER COLUMN {q(colname)} ADD GENERATED {when} AS IDENTITY "
                            f"(SEQUENCE NAME {q(final_seq)})",
                            "attaching IDENTITY is a catalog change; it creates the sequence Postgres would name"))
                        rw.steps.append(Step(
                            f"SELECT setval({final_seq!r}::regclass, (SELECT last_value FROM {q(seq)}), "
                            f"(SELECT is_called FROM {q(seq)}))",
                            "the identity continues where the numbering of existing rows stopped"))
                        rw.steps.append(Step(f"DROP SEQUENCE {q(seq)}", "the temporary numbering sequence is no longer needed"))
                        rw.changed = True
                        continue
                    if special or serial:
                        if rewrote:
                            rw.manual.append(f"line {st.line}: adding this column rewrites the whole table under ACCESS "
                                             "EXCLUSIVE and has no online form. Add a plain nullable column, fill it in "
                                             "batches, then attach the sequence or keep the value in sync with a trigger.")
                        pending.append(cmd)
                        continue
                    if volatile and _int_pk(t):
                        flush()
                        q = quote_ident
                        colname = d.colname
                        d2 = copy.deepcopy(d)
                        d2.constraints = tuple(c for c in cons if c.contype not in (ConstrType.CONSTR_DEFAULT,
                                                                                    ConstrType.CONSTR_NOTNULL))
                        c2 = copy.deepcopy(cmd)
                        c2.def_ = d2
                        n2 = ast.AlterTableStmt(relation=node.relation, cmds=(c2,), objtype=node.objtype)
                        expr = _deparse(default.raw_expr)
                        rw.steps.append(Step(_deparse(n2), "a nullable column with no default is a catalog change"))
                        rw.steps.append(Step(f"ALTER TABLE {rel} ALTER COLUMN {q(colname)} SET DEFAULT {expr}",
                                             "new rows get the value from now on"))
                        upd = parse_sql(f"UPDATE {rel} SET {q(colname)} = {expr} WHERE {q(colname)} IS NULL")[0].stmt
                        body = _batched("", upd, rel, _int_pk(t), batch)
                        rw.steps.append(Step(body, f"existing rows are filled in batches of {batch:,} keys"))
                        if notnull:
                            not_null_dance(rel, colname, "NOT NULL is added last, without a blocking scan")
                        rw.volatile_columns.append(f"{k}.{colname}")
                        rw.changed = True
                        continue
                    if volatile:
                        rw.manual.append(f"line {st.line}: this default is evaluated per row, so the table is rewritten "
                                         "under ACCESS EXCLUSIVE. Add the column without a default, set the default, then "
                                         "backfill in batches.")
                    pending.append(cmd)
                    continue
                if sub == AlterTableType.AT_AlterColumnType and rewrote and not _partitioned(t):
                    typ = None
                    dtyp = getattr(cmd, "def_", None)
                    if dtyp is not None and getattr(dtyp, "typeName", None) is not None:
                        typ = _deparse(dtyp.typeName)
                    elif dtyp is not None:
                        typ = _deparse(dtyp)
                    pk = _int_pk(t)
                    colname = cmd.name
                    constrained = False
                    for con in (t or {}).get("constraints") or []:
                        if colname in (con.get("cols") or []):
                            constrained = True
                    if typ and pk and not constrained:
                        flush()
                        q = quote_ident
                        tmp = (colname[:40] + "_lcnew")
                        rw.steps.append(Step(f"ALTER TABLE {rel} ADD COLUMN {q(tmp)} {typ}",
                                             "new column of the target type; a catalog change"))
                        upd = parse_sql(f"UPDATE {rel} SET {q(tmp)} = {q(colname)}::{typ}")[0].stmt
                        body = _batched("", upd, rel, pk, batch)
                        rw.steps.append(Step(body, f"backfill in batches of {batch:,} keys; row locks last milliseconds"))
                        c = _col(t, colname)
                        if c is not None and c["notnull"]:
                            not_null_dance(rel, tmp, "NOT NULL on the new column is proven online")
                        rw.steps.append(Step(f"ALTER TABLE {rel} DROP COLUMN {q(colname)}",
                                             "short ACCESS EXCLUSIVE; the data already lives in the new column"))
                        rw.steps.append(Step(f"ALTER TABLE {rel} RENAME COLUMN {q(tmp)} TO {q(colname)}"))
                        for idx in (t or {}).get("indexes") or []:
                            cols = idx.get("cols") or []
                            if not idx.get("primary") and not idx.get("unique") and cols == [colname] and not idx.get("has_expr") and not idx.get("partial"):
                                iname = idx.get("name") or f"{colname}_idx"
                                concurrent_index(f"CREATE INDEX CONCURRENTLY {quote_ident(iname)} ON {rel} ({q(colname)})",
                                                 "rebuild a simple index that the dropped column took with it")
                        rw.changed = True
                        continue
                    rw.manual.append(
                        f"line {st.line}: changing the type of {cmd.name} rewrites the table and its indexes under ACCESS "
                        "EXCLUSIVE; there is no single-statement online form. Expand and contract: add a new column of "
                        "the target type, keep it in sync with a trigger, backfill in batches, then swap the names in "
                        "one short transaction and drop the old column.")
                    pending.append(cmd)
                    continue
                pending.append(cmd)
            flush()
            continue

        if isinstance(node, ast.DoStmt):
            extracted = extract_dynamic_sql(st.sql)
            idx_nodes = []
            usable = bool(extracted)
            for frag in extracted:
                try:
                    inner = parse_sql(frag if frag.rstrip().endswith(";") else frag + ";")[0].stmt
                except Exception:
                    usable = False
                    break
                if isinstance(inner, ast.IndexStmt) and not inner.concurrent:
                    idx_nodes.append(inner)
                else:
                    usable = False
                    break
            if usable and idx_nodes:
                for inner in idx_nodes:
                    k = _key_of(tables, inner.relation, new_tables)
                    if inner.concurrent or k in new_tables or (k is not None and k not in tables):
                        continue
                    if _partitioned(tables.get(k)):
                        rw.manual.append(_PARTITIONED_INDEX_NOTE.format(line=st.line, rel=k))
                        continue
                    n2 = copy.deepcopy(inner)
                    n2.concurrent = True
                    concurrent_index(_deparse(n2), "dynamic CREATE INDEX, built without blocking writes")
                    rw.changed = True
                if rw.changed:
                    continue
            keep(st)
            continue

        if isinstance(node, (ast.VacuumStmt, ast.ClusterStmt)):
            full = isinstance(node, ast.ClusterStmt) or any(getattr(o, "defname", "") == "full" for o in (node.options or ()))
            if full:
                rw.manual.append(f"line {st.line}: this rewrites the table under ACCESS EXCLUSIVE. pg_repack or pg_squeeze "
                                 "do the same work online.")
            keep(st)
            continue
        keep(st)
    return rw


# ------------------------------------------------------------------------------------------
# wiring into the engine: measure the rewrite and compare end states
# ------------------------------------------------------------------------------------------

def _new_constraint_names(base_fp: dict, after_fp: dict) -> dict:
    """(table, contype, cols) -> name for constraints the migration created."""
    import re
    out = {}
    old = {(r[0], r[1]) for r in base_fp.get("constraints", [])}
    for table, name, contype, cdef, _valid in after_fp.get("constraints", []):
        if (table, name) in old:
            continue
        cols: tuple = ()
        m = re.match(r"(?:FOREIGN KEY|UNIQUE|PRIMARY KEY)\s*\(([^)]*)\)", cdef)
        if m:
            cols = tuple(c.strip().strip('"') for c in m.group(1).split(","))
        out[(table, contype, cols)] = name
        out.setdefault((table, contype, ()), name)
    return out


def _budget_batch(engine, rep) -> int:
    """v8: size key-range batches from the forecast so one batch holds its row locks for at most a third of the
    budget (v7 used a fixed 10,000 keys; on a small budget a batch could itself go over and the rewrite was only
    'partial', see the integration test). Never larger than BATCH_ROWS, never under 500 keys."""
    pol = engine.opt.policy
    best = BATCH_ROWS
    for ep in rep.episodes:
        if ep.blocks != "row-write":
            continue
        budget = pol.budget_for(ep)
        n = float(engine.prod_rows.get(ep.table) or 0.0)
        secs = sum(f.seconds for f in rep.statements if ep.first_stmt <= f.index <= ep.last_stmt)
        if budget > 0 and n > 0 and secs > 0:
            best = min(best, max(500, int(n * (budget / 3.0) / secs)))
    return int(best)


def attach_fixes(engine, units, reports, m) -> None:
    from .engine import Unit, _dur
    from .pgconn import connect
    from .sqlsplit import split_statements
    from .verify import data_digest, diff_data, diff_fingerprints, schema_fingerprint

    for ui, (u, rep) in enumerate(zip(units, reports)):
        if rep.verdict not in ("dangerous", "borderline"):
            continue
        # A lock rewrite preserves the original effect, including any loss.
        # Keep legacy scoped backfill comparisons solely as timing evidence.
        if rep.risks and (engine.opt.raw_sql or rep.lock_verdict not in ("dangerous", "borderline")
                          or any(r.code != "scoped-update" for r in rep.risks)):
            continue
        over = {f.table for f in rep.findings if f.code == "blocks" and f.table}
        dml_tables = {ep.table for ep in rep.episodes if ep.table in over} | {
            ep.table for ep in rep.episodes if ep.blocks == "read+write" and ep.table in over}
        state: dict = {}

        def grab(dsn, results, key):
            conn = connect(dsn, autocommit=True, app="lockcast-verify")
            try:
                state[key + "_schema"] = schema_fingerprint(conn)
                state[key + "_data"] = data_digest(conn, sorted(set(m["plan"].touched)))
            finally:
                conn.close()

        # end state of the original, and the names Postgres chose for unnamed constraints
        seed = engine.seed()
        conn = connect(engine.builder.db_dsn(seed.dbname), autocommit=True, app="lockcast-verify")
        try:
            base_fp = schema_fingerprint(conn)
        finally:
            conn.close()
        prefix_units = units[:ui]
        try:
            engine._run_units(seed.dbname, prefix_units + [u], [], after=lambda d, r: grab(d, r, "seed_orig"), observe=False)
        except Exception:
            continue
        learned = _new_constraint_names(base_fp, state.get("seed_orig_schema", {}))
        rw = propose(u.statements, rep.statements, engine.profile, learned=learned,
                     pg_version=engine.builder.version or 160000, dml_tables=dml_tables,
                     batch=_budget_batch(engine, rep))
        fix: dict = {"status": "none", "manual": rw.manual, "notes": rw.notes}
        if rep.risks:
            fix["scope"] = "locks-only"
            fix["notes"] = [*rw.notes, "This preserves the overwrite. Data safety still needs review."]
        held_across = any(ep.first_stmt != ep.last_stmt and ep.blocks != "row-write" for ep in rep.episodes)
        if not rw.changed and u.tx_mode == "file" and held_across:
            # nothing to restructure, but the lock is only long because the whole file is one
            # transaction: the same statements, each committed on its own, are the rewrite
            rw.changed = True
            rw.notes.append("the statements are unchanged; they are run one transaction each")
        pol = engine.opt.policy
        budgets = [pol.budget_for(ep) for ep in rep.episodes if ep.blocks != "row-write"]
        if not budgets:
            budgets = [pol.budget_for(ep) for ep in rep.episodes]
        if not budgets:
            from .policy import budget_seconds
            fallback = budget_seconds(pol.profile)
        else:
            fallback = min(budgets)
        lock_timeout = lock_timeout_for(fallback)
        queued = [ep for ep in rep.episodes if ep.wait and pol.include_queue and ep.blocks != "row-write"
                  and ep.seconds <= pol.budget_for(ep) < ep.seconds + ep.wait["p90"]]
        if not rw.changed and queued:
            # the lock is short; the danger is the queue that forms behind the migration while it
            # waits for running transactions. A lock_timeout under the budget bounds that queue.
            rw.changed = True
            rw.notes.append(f"the statements are unchanged; lock_timeout = {lock_timeout} bounds how long queries "
                            "queue behind the migration while it waits for running transactions. If it times out, "
                            "nothing was changed: run it again")
        if not rw.changed:
            if not rw.manual:
                rw.manual.append("the stall comes from a statement lockcast measures but does not restructure "
                                 "(dynamic SQL in a DO block or function, or an explicit LOCK); apply the rewrite "
                                 "for the statement it runs inside that block")
            rep.fix = fix
            continue
        sql = rw.sql(lock_timeout=lock_timeout)
        sts = split_statements(sql)
        fu = Unit(path=u.path + " (safe rewrite)", sql=sql, statements=sts, tx_mode="statement")
        fix.update({"sql": sql, "steps": [{"sql": s.sql, "why": s.why} for s in rw.steps]})
        try:
            engine.log("checking the safe rewrite on the same twins")
            engine.adopt_intent([x.statements for x in prefix_units] + [u.statements, sts])
            m2 = engine.measure(prefix_units + [fu], after_top=lambda d, r: grab(d, r, "top_fix"))
            frep = engine.judge(prefix_units + [fu], m2)[-1]
            if engine.opt.raw_sql:
                engine._integrity_gate([frep], m2)
            top = m2["twins"][0].dbname if m2["twins"] else engine.seed().dbname
            settings = []
            engine._run_units(top, prefix_units + [u], settings, after=lambda d, r: grab(d, r, "top_orig"), observe=False)
        except Exception as exc:
            fix.update({"status": "unverified", "reason": f"could not be measured: {exc}"})
            rep.fix = fix
            continue
        schema_diff = diff_fingerprints(state.get("top_orig_schema", {}), state.get("top_fix_schema", {}))
        d_orig, d_fix = state.get("top_orig_data", {}), state.get("top_fix_data", {})
        for vc in rw.volatile_columns:
            tkey, col = vc.rsplit(".", 1)
            for d in (d_orig, d_fix):
                if tkey in d:
                    d[tkey]["columns"].pop(col, None)
        data_diff = diff_data(d_orig, d_fix)
        fix.update({
            "verdict": frep.verdict, "worst_seconds": frep.worst_seconds, "total_seconds": frep.total_seconds,
            "error": frep.error, "schema_identical": not schema_diff, "schema_diff": schema_diff[:20],
            "data_identical": not data_diff, "data_diff": data_diff[:20],
            "volatile_columns": rw.volatile_columns,
            "episodes": [{"table": e.table, "blocks": e.blocks, "seconds": e.seconds, "mode": e.mode} for e in frep.episodes
                         if e.seconds > 0.0005],
            "findings": [{"level": f.level, "code": f.code, "message": f.message} for f in frep.findings
                         if f.level == "danger"],
        })
        p_to = [e.wait["p_timeout"] for e in frep.episodes if e.wait and e.wait.get("p_timeout") is not None]
        if p_to and max(p_to) > 0:
            fix["notes"] = list(fix["notes"]) + [
                f"at the sampled production activity about {max(p_to):.0%} of attempts would hit lock_timeout "
                f"({lock_timeout}) and have to be run again"]
        ok = frep.verdict == "safe" and not schema_diff and not data_diff
        if ok:
            fix["status"] = "verified"
            fix["summary"] = (f"longest stall {_dur(rep.worst_seconds)} -> {_dur(frep.worst_seconds)}; "
                              f"run time {_dur(rep.total_seconds)} -> {_dur(frep.total_seconds)}; same schema and data")
        elif frep.verdict == "fails":
            fix["status"] = "unverified"
            fix["reason"] = f"the rewrite failed on the twin: {frep.error}"
        elif schema_diff or data_diff:
            fix["status"] = "unverified"
            fix["reason"] = "the rewrite does not end in the same state as the original"
        else:
            fix["status"] = "partial"
            fix["reason"] = ("the rewrite is equivalent and stalls less, but is still over budget: "
                             f"{_dur(rep.worst_seconds)} -> {_dur(frep.worst_seconds)}")
        rep.fix = fix
