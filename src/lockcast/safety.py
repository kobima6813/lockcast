"""Static review of possible data loss, independent of lock durations and twin contents.

Candidates are individual, deliberately different first steps. No original predicate,
expression, or user-defined type is interpolated into a candidate.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator

import pglast
from pglast import ast
from pglast.enums import A_Expr_Kind, BoolExprType, DropBehavior, OnConflictAction

from .safety_types import check_type
from .sqlsplit import Statement


@dataclass
class Risk:
    code: str
    category: str
    statement: int
    line: int
    table: str
    message: str
    advice: str
    alternative_sql: str | None = None
    estimated_rows: int | None = None
    column: str = ""


def _nodes(node) -> Iterator[ast.Node]:
    """Include writes in CTEs, even under an apparently read-only SELECT."""
    work = [node]
    while work:
        value = work.pop()
        if isinstance(value, ast.Node):
            yield value
            work.extend(getattr(value, field) for field in value)
        elif isinstance(value, (tuple, list)):
            work.extend(reversed(value))


def _truth(expr) -> bool | None:
    """Recognize common constant predicates. Unknown never waives review."""
    if isinstance(expr, ast.A_Const) and isinstance(expr.val, ast.Boolean):
        return expr.val.boolval
    if isinstance(expr, ast.BoolExpr):
        values = [_truth(a) for a in expr.args or ()]
        if expr.boolop == BoolExprType.NOT_EXPR:
            return None if values[0] is None else not values[0]
        if expr.boolop == BoolExprType.OR_EXPR:
            return True if True in values else None if None in values else False
        return False if False in values else None if None in values else True
    if isinstance(expr, ast.A_Expr) and expr.kind == A_Expr_Kind.AEXPR_OP and expr.name and len(expr.name) == 1:
        left, right = expr.lexpr, expr.rexpr
        if isinstance(left, ast.A_Const) and isinstance(right, ast.A_Const):
            op = expr.name[0].sval
            if isinstance(left.val, ast.Integer) and isinstance(right.val, ast.Integer):
                x, y = left.val.ival, right.val.ival
                if x is None or y is None:
                    return None
                return {"=": x == y, "<>": x != y, "<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}.get(op)
            if op == "=" and isinstance(left.val, ast.String) and left.val == right.val:
                return True
    return None


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sibling(name: str, suffix: str) -> str:
    # PostgreSQL's default identifier limit is 63 *bytes*. Preserve the suffix.
    return _quoted(name.encode("utf-8")[:63 - len(suffix)].decode("utf-8", "ignore") + suffix)


@dataclass
class _Target:
    key: str
    name: str
    sql: str
    table: dict


def _target(tables: dict, rv) -> _Target:
    parts = [part for part in (rv.catalogname, rv.schemaname, rv.relname) if part]
    key = f"{rv.schemaname or 'public'}.{rv.relname}"
    if not rv.schemaname and key not in tables:
        hits = [k for k, t in tables.items() if t.get("name") == rv.relname]
        key = hits[0] if len(hits) == 1 else rv.relname
    return _Target(key, rv.relname, ".".join(_quoted(part) for part in parts), tables.get(key, {}))


def _body_queries(value) -> Iterator[str]:
    """Best effort on libpg_query's PL/pgSQL tree. Do not execute or expand SQL."""
    if isinstance(value, list):
        for item in value:
            yield from _body_queries(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "PLpgSQL_expr" and item.get("parseMode") == 0:
                yield item["query"]
            elif key == "PLpgSQL_stmt_dynexecute":
                expr = item["query"]["PLpgSQL_expr"]["query"]
                tree = pglast.parse_sql("SELECT " + expr)[0].stmt
                if not isinstance(tree, ast.SelectStmt) or not tree.targetList:
                    continue
                v = tree.targetList[0].val
                if isinstance(v, ast.A_Const) and isinstance(v.val, ast.String) and v.val.sval:
                    yield v.val.sval
            else:
                yield from _body_queries(item)


def _body_statements(st: Statement) -> Iterator[ast.Node]:
    node = st.node
    if not isinstance(node, (ast.DoStmt, ast.CreateFunctionStmt)):
        return
    opts = node.args if isinstance(node, ast.DoStmt) else node.options
    args = {opt.defname: opt.arg for opt in opts or ()}
    language = getattr(args.get("language"), "sval", "plpgsql").lower()
    if language == "sql" and "as" in args:
        queries = iter([args["as"][0].sval])
    elif language == "plpgsql":
        queries = _body_queries(pglast.parse_plpgsql(st.sql))
    else:
        return
    for query in queries:
        try:
            for raw in pglast.parse_sql(query):
                if raw.stmt:
                    yield raw.stmt
        except Exception:
            # Variables and procedural syntax need not parse as standalone SQL.
            # The enclosing program is always marked unverified.
            continue


# Known statement families. This is a loss classifier, not a sandbox or an
# authorization list. Unrecognised statements require review even on a fast twin.
_KNOWN = {
    "AlterTableStmt", "IndexStmt", "CreateStmt", "CreateTableAsStmt", "CreateSchemaStmt",
    "CreateSeqStmt", "CreateEnumStmt", "AlterEnumStmt", "ViewStmt", "CommentStmt",
    "SelectStmt", "UpdateStmt", "DeleteStmt", "InsertStmt", "MergeStmt", "TruncateStmt",
    "DropStmt", "DropdbStmt", "DropOwnedStmt", "RenameStmt", "TransactionStmt",
    "VariableSetStmt", "VariableShowStmt", "LockStmt", "ReindexStmt", "VacuumStmt",
    "ClusterStmt", "ExplainStmt", "DoStmt", "CreateFunctionStmt", "CallStmt",
}
# Common expressions used in migrations. Function names alone cannot establish
# which overload PostgreSQL will bind. Rehearse only on an isolated server.
_COMMON_CALLS = {
    "count", "max", "min", "sum", "avg", "lower", "upper", "length", "char_length",
    "now", "clock_timestamp", "date_trunc", "to_tsvector", "gen_random_uuid",
    "pg_sleep", "generate_series", "md5", "concat", "abs", "round", "substring",
}

_REVIEW = "Split this into explicit, reviewable SQL. Inspect side effects and rerun the check before applying."
_CASCADE = "Inventory dependent objects and foreign keys. Check each change separately without CASCADE."
_RENAME = ("Retire application references first. A quarantine rename keeps the data but can break callers. "
           "Check for name conflicts and reverse the rename if needed.")
_RETIRE = ("Add a nullable retirement timestamp to retain all rows. After updating readers, "
           "mark only approved keys in batches and clear the marker to undo. Check name conflicts first.")
_STAGE = ("First count the whole table without modifying rows. This count does not apply the original filter. "
          "Review a bounded list of keys, retain the original values and test restoration before any write.")


def _marker(target: _Target) -> str:
    return f'ALTER TABLE {target.sql} ADD COLUMN "lockcast_retired_at" pg_catalog.timestamptz;'


class _Review:
    def __init__(self, st: Statement, tables: dict):
        self.st = st
        self.tables = tables
        self.risks: list[Risk] = []
        self.context = ""

    def add(self, code: str, message: str, advice: str, target: _Target | None = None, sql: str | None = None,
            *, whole: bool = False, column: str = "", category: str = "data-loss") -> None:
        rows = None
        if target and whole and not self.context and target.table.get("kind") != "p":
            n = target.table.get("rows")
            if n is not None and n >= 0:
                rows = round(n)
                message += f" The profile estimates about {rows:,} rows in the target table."
        self.risks.append(Risk(code, category, self.st.index, self.st.line, target.key if target else "",
                               self.context + message, advice, sql, rows, column))

    def drop(self, node) -> None:
        kind = node.removeType.name
        if kind in {"OBJECT_TABLE", "OBJECT_FOREIGN_TABLE", "OBJECT_MATVIEW"}:
            for obj in node.objects:
                names = [v.sval for v in obj]
                rv = ast.RangeVar(relname=names[-1], schemaname=names[-2] if len(names) > 1 else None,
                                  catalogname=names[-3] if len(names) > 2 else None)
                t = _target(self.tables, rv)
                if kind == "OBJECT_TABLE":
                    sql = f"ALTER TABLE {t.sql} RENAME TO {_sibling(t.name, '__retired')};"
                    self.add("drop-table", f"DROP TABLE removes {t.sql} and its stored rows.", _RENAME, t, sql, whole=True)
                else:
                    self.add("drop-relation", f"Dropping {t.sql} removes a stored result or its access path.",
                             "Keep the relation until all consumers and recovery procedures are reviewed.", t)
        elif kind == "OBJECT_SCHEMA":
            for obj in node.objects:
                self.add("drop-schema", f"DROP SCHEMA removes {_quoted(obj.sval)} and can remove all contained data with CASCADE.",
                         "Keep the schema. Inventory and retire each object separately.")
        elif kind not in {"OBJECT_INDEX", "OBJECT_VIEW"}:
            self.add("drop-object", f"Review dependencies and recovery for DROP {kind[7:].replace('_', ' ')}.",
                     _CASCADE, category="unverified")

    def alter(self, node) -> None:
        sql: str | None
        t = _target(self.tables, node.relation)
        for cmd in node.cmds:
            subtype = cmd.subtype.name
            if subtype == "AT_DropColumn":
                col = _quoted(cmd.name)
                sql = f"ALTER TABLE {t.sql} RENAME COLUMN {col} TO {_sibling(cmd.name, '__retired')};"
                self.add("drop-column", f"DROP COLUMN discards stored values of {t.sql}.{col}.",
                         _RENAME, t, sql, whole=True, column=cmd.name)
            elif subtype == "AT_AlterColumnType":
                check = check_type(cmd, t.table)
                if check:
                    code, reason, typ = check
                    sql = f"ALTER TABLE {t.sql} ADD COLUMN {_sibling(cmd.name, '__staged')} {typ};" if typ else None
                    self.add(code, f"Changing {t.sql}.{_quoted(cmd.name)} from {reason}.",
                             "Keep the original column. Add a nullable sibling, validate range and round trips, "
                             "then review exceptions before switching readers.", t, sql, column=cmd.name,
                             category="unverified" if code == "unknown-conversion" else "data-loss")
            elif subtype in {"AT_DetachPartition", "AT_SetUnLogged", "AT_SetExpression"}:
                self.add("alter-data", f"{subtype[3:]} may affect visibility, durability or stored values on {t.sql}.",
                         _REVIEW, t, category="unverified")

    def dml(self, node) -> None:
        t = _target(self.tables, node.relation)
        preview = f"SELECT pg_catalog.count(*) FROM {t.sql};"
        if isinstance(node, ast.MergeStmt):
            actions = {clause.commandType.name for clause in node.mergeWhenClauses or ()}
            if actions & {"CMD_DELETE", "CMD_UPDATE"}:
                self.add("merge-write", f"MERGE can delete or overwrite matching rows in {t.sql}.", _STAGE, t, preview)
            return
        if isinstance(node, ast.InsertStmt):
            conflict = node.onConflictClause
            if conflict and conflict.action == OnConflictAction.ONCONFLICT_UPDATE:
                self.add("upsert", f"ON CONFLICT DO UPDATE can overwrite existing values in {t.sql}.",
                         _STAGE, t, preview, category="unverified")
            return
        delete = isinstance(node, ast.DeleteStmt)
        op = "DELETE" if delete else "UPDATE"
        where = node.whereClause
        unrestricted = where is None or _truth(where) is True
        if unrestricted:
            detail = "without WHERE" if where is None else "with an always-true WHERE"
            message = f"{op} {detail} may affect every row in {t.sql}."
            code = op.lower() + "-all"
        else:
            message = f"{op} can {'remove rows' if delete else 'overwrite values'} in {t.sql}. Filter selectivity is unknown."
            code = "scoped-" + op.lower()
        if delete:
            children = [key for key, tab in self.tables.items() for fk in tab.get("constraints", ())
                        if fk.get("ref_table") == t.key and re.search(r"ON DELETE CASCADE\b", fk.get("def") or "", re.I)]
            if children:
                message += " ON DELETE CASCADE may also delete rows in " + ", ".join(sorted(set(children))) + "."
        self.add(code, message, _RETIRE if delete else _STAGE, t, _marker(t) if delete else preview,
                 whole=unrestricted and not (node.usingClause if delete else node.fromClause),
                 category="data-loss" if delete or unrestricted else "unverified")

    def inspect(self, root) -> None:
        if isinstance(root, ast.ExplainStmt):
            if not any(o.defname == "analyze" and getattr(o.arg, "sval", "true").lower() not in {"false", "off", "0"}
                       for o in root.options or ()):
                return  # the wrapped statement is planned only
            root = root.query
        if type(root).__name__ not in _KNOWN:
            self.add("unsupported-sql", f"{type(root).__name__} has no data safety model.", _REVIEW, category="unverified")
        for node in _nodes(root):
            if isinstance(node, ast.DropStmt):
                self.drop(node)
            elif isinstance(node, (ast.DropdbStmt, ast.DropOwnedStmt)):
                self.add("drop-objects", "DROP DATABASE or DROP OWNED can remove entire sets of stored data.",
                         "Keep these objects. Inventory affected databases, tables and owners before retirement.")
            elif isinstance(node, ast.TruncateStmt):
                for rv in node.relations or ():
                    t = _target(self.tables, rv)
                    self.add("truncate", f"TRUNCATE removes all rows from {t.sql}.", _RETIRE, t, _marker(t), whole=True)
            elif isinstance(node, ast.AlterTableStmt):
                self.alter(node)
            elif isinstance(node, (ast.DeleteStmt, ast.UpdateStmt, ast.MergeStmt, ast.InsertStmt)):
                self.dml(node)
            elif isinstance(node, ast.Constraint) and node.fk_del_action == "c":
                self.add("cascade-fk", "ON DELETE CASCADE permits future deletes to remove referencing rows.",
                         "Review the retention policy and consider ON DELETE RESTRICT.", category="unverified")
            elif isinstance(node, ast.FuncCall):
                parts = tuple(p.sval for p in node.funcname or ())
                if parts[:-1] not in ((), ("pg_catalog",)) or parts[-1] not in _COMMON_CALLS:
                    self.add("unknown-function", "A function call may have side effects outside the visible SQL.",
                             _REVIEW, category="unverified")
            if getattr(node, "behavior", None) is DropBehavior.DROP_CASCADE:
                self.add("cascade", "CASCADE may remove dependent objects or additional rows beyond the named targets.",
                         _CASCADE)

    def run(self) -> list[Risk]:
        if isinstance(self.st.node, (ast.DoStmt, ast.CreateFunctionStmt, ast.CallStmt)):
            program = {"CallStmt": "CALL", "CreateFunctionStmt": "A function or procedure", "DoStmt": "A DO block"}
            self.add("opaque-program", f"{program[self.st.kind]} can run procedural or dynamic SQL. Review its effects.",
                     _REVIEW, category="unverified")
            if isinstance(self.st.node, ast.CallStmt):
                return self.risks
            self.context = "This effect is possible if the body runs. "
            try:
                for inner in _body_statements(self.st):
                    self.inspect(inner)
            except Exception:
                # PL/pgSQL parsing is best effort across pglast versions.
                # An opaque program has already been flagged above.
                pass
        self.inspect(self.st.node)
        return self.risks


def analyze(statements: list[Statement], profile: dict) -> list[Risk]:
    """Review every parsed statement, even when another statement failed."""
    risks = []
    for st in statements:
        if st.parse_error:  # reported separately as FAILS
            continue
        review = _Review(st, profile.get("tables") or {})
        try:
            risks.extend(review.run())
        except (TypeError, ValueError, AttributeError, IndexError, KeyError, RecursionError):
            review.add("unsupported-sql", f"Unable to fully inspect {st.kind}.", _REVIEW, category="unverified")
            risks.extend(review.risks)
    return risks


def rename_risks(statements: list[Statement], profile: dict) -> list[Risk]:
    """A rename can preserve every value while breaking clients that use the old name."""
    risks = []
    for st in statements:
        node = st.node
        if not isinstance(node, ast.RenameStmt) or not node.relation or not node.renameType or not node.newname:
            continue
        kind = node.renameType.name
        if kind not in {"OBJECT_TABLE", "OBJECT_COLUMN"}:
            continue
        table = _target(profile["tables"], node.relation)
        col = (node.subname or "") if kind == "OBJECT_COLUMN" else ""
        old = f"{table.sql}.{_quoted(col)}" if col else table.sql
        name = "column" if col else "table"
        risks.append(Risk(
            "rename-" + name, "application-compatibility", st.index, st.line, table.key,
            f"Renaming {name} {old} to {_quoted(node.newname)} preserves stored values but can break running "
            "applications, jobs and queries that still use the old name.",
            "Human review required. Migrate readers and writers first, check dependencies and plan the reverse rename.",
            column=col,
        ))
    return risks
