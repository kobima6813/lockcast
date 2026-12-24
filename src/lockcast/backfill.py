"""Recognize the first initialization of a new, empty column in developer checks."""
from __future__ import annotations

from typing import TYPE_CHECKING

from pglast import ast
from pglast.enums import TransactionStmtKind

from .safety import _nodes
from .sqlsplit import split_statements

if TYPE_CHECKING:
    from .engine import Unit


def _custom_check(node) -> bool:
    # pg_dump qualifies user-defined functions. Allow a short list of familiar
    # system checks but do not assume arbitrary calls in a CHECK are pure.
    allowed = {"length", "char_length", "octet_length", "lower", "upper", "btrim", "abs"}
    for constraint in _nodes(node):
        if isinstance(constraint, ast.Constraint) and getattr(constraint.contype, "name", None) == "CONSTR_CHECK":
            for part in _nodes(constraint.raw_expr):
                if isinstance(part, ast.FuncCall):
                    names = tuple(p.sval for p in part.funcname or ())
                    if not names or names[:-1] not in ((), ("pg_catalog",)) or names[-1] not in allowed:
                        return True
    return False


def table_effects(profile: dict, key: str) -> bool:
    """Check for inheritance, triggers, rules, policies and unfamiliar CHECK calls.

    Table metadata only records the first parent. Inspect pg_dump for additional
    inheritance edges as well as triggers and rules. Missing evidence means review.
    """
    tables = profile.get("tables") or {}
    table = tables.get(key) or {}
    schema = profile.get("schema") or {}
    ns, name = table.get("schema"), table.get("name")
    if (not ns or not name or key != f"{ns}.{name}" or key.count(".") != 1
            or table.get("kind") != "r" or table.get("is_partition") or table.get("partition_of")
            or any(t.get("partition_of") == key for t in tables.values())):
        return True

    def matches(rel):
        return rel and rel.relname == name and rel.schemaname in (None, ns)

    for section in ("pre_data", "post_data"):
        if not isinstance(schema.get(section), str):
            return True
        for st in split_statements(schema[section]):
            node = st.node
            if st.parse_error or isinstance(node, ast.CreateEventTrigStmt):
                return True
            if isinstance(node, (ast.CreateTrigStmt, ast.RuleStmt)) and matches(node.relation):
                return True
            if isinstance(node, (ast.CreatePolicyStmt, ast.AlterPolicyStmt)) and matches(node.table):
                return True
            if isinstance(node, ast.CreateForeignTableStmt):
                node = node.base
            if isinstance(node, (ast.CreateStmt, ast.AlterTableStmt)) and matches(node.relation) and _custom_check(node):
                return True
            if isinstance(node, ast.CreateStmt) and node.inhRelations:
                if matches(node.relation) or any(matches(parent) for parent in node.inhRelations):
                    return True
            if isinstance(node, ast.AlterTableStmt):
                for cmd in node.cmds or ():
                    if cmd.subtype.name == "AT_AddInherit" and (matches(node.relation) or matches(cmd.def_)):
                        return True
                    if cmd.subtype.name == "AT_AttachPartition" and (matches(node.relation) or matches(cmd.def_.name)):
                        return True
    return False


_PLAIN = {
    "bool", "int2", "int4", "int8", "text", "varchar", "bpchar", "float4", "float8", "numeric",
    "date", "time", "timetz", "timestamp", "timestamptz", "interval", "uuid", "bytea", "json", "jsonb",
}


def _empty_column(cmd) -> bool:
    """Require an unconditional ADD, built-in scalar type, and no value source."""
    col = cmd.def_
    if cmd.subtype.name != "AT_AddColumn" or cmd.missing_ok or not isinstance(col, ast.ColumnDef):
        return False
    typ = col.typeName
    if not typ:
        return False
    names = [p.sval for p in typ.names or ()]
    return bool(names and names[:-1] in ([], ["pg_catalog"]) and names[-1] in _PLAIN
                and not typ.arrayBounds and not typ.setof and not typ.pct_type
                and all(isinstance(m, ast.A_Const) and isinstance(m.val, ast.Integer) for m in typ.typmods or ())
                and all(c.contype.name == "CONSTR_NULL" for c in col.constraints or ())
                and not col.collClause and not col.raw_default and not col.is_not_null)


def fresh_updates(unit: Unit, profile: dict) -> set[tuple[int, str]]:
    """Recognize one atomic ADD/UPDATE pair, returning the exact expected write.

    The ADD takes an exclusive lock until commit. Splitting the pair into
    transactions, even with adjacent statements, could overwrite a concurrent
    write. Other commands could change name resolution or fill the new columns.
    """
    statements = unit.statements
    if unit.tx_mode == "written":
        if (len(statements) != 4 or not isinstance(statements[0].node, ast.TransactionStmt)
                or statements[0].node.kind not in (TransactionStmtKind.TRANS_STMT_BEGIN, TransactionStmtKind.TRANS_STMT_START)
                or not isinstance(statements[-1].node, ast.TransactionStmt)
                or statements[-1].node.kind != TransactionStmtKind.TRANS_STMT_COMMIT):
            return set()
        statements = statements[1:3]
    elif unit.tx_mode != "file":
        return set()
    if len(statements) != 2:
        return set()
    add, update = (s.node for s in statements)
    if not isinstance(add, ast.AlterTableStmt) or not isinstance(update, ast.UpdateStmt):
        return set()
    rel = add.relation
    if not rel or not add.objtype or not add.cmds or not update.targetList:
        return set()
    if (add.objtype.name != "OBJECT_TABLE" or add.missing_ok or rel.catalogname or rel != update.relation
            or update.withClause or update.fromClause or update.whereClause or getattr(update, "returningList", None)
            or getattr(update, "returningClause", None) or not all(_empty_column(c) for c in add.cmds)):
        return set()
    fresh = {c.def_.colname for c in add.cmds}
    targets = {t.name for t in update.targetList}
    if len(fresh) != len(add.cmds) or len(targets) != len(update.targetList) or not targets <= fresh:
        return set()
    if any(t.indirection or not isinstance(t.val, ast.A_Const) for t in update.targetList):
        return set()
    key = f"{rel.schemaname or 'public'}.{rel.relname}"
    tables = profile.get("tables") or {}
    table = tables.get(key)
    if (not table or not table.get("columns") or any(c["name"] in fresh or c.get("generated") for c in table["columns"])
            or any(i.get("has_expr") or i.get("partial") for i in table.get("indexes", ()))
            or (not rel.schemaname and sum(t.get("name") == rel.relname for t in tables.values()) != 1)
            or table_effects(profile, key)):
        return set()
    return {(statements[1].index, key)}


def _column_name(expr, rel, columns: dict) -> str | None:
    if not isinstance(expr, ast.ColumnRef) or not expr.fields or not all(isinstance(v, ast.String) for v in expr.fields):
        return None
    parts = [v.sval for v in expr.fields]
    alias = rel.alias.aliasname if rel.alias else rel.relname
    if parts[:-1] not in ([], [alias]) and (rel.alias or parts[:-1] != [rel.schemaname or "public", rel.relname]):
        return None
    return parts[-1] if parts[-1] in columns else None


def _filtered(expr, rel, columns: dict) -> bool:
    """Recognize ordinary row filters. A WHERE clause by itself is not sufficient."""
    if isinstance(expr, ast.BoolExpr):
        return (getattr(expr.boolop, "name", "") == "AND_EXPR" and bool(expr.args)
                and all(_filtered(a, rel, columns) for a in expr.args or ()))
    if isinstance(expr, ast.NullTest):
        col = _column_name(expr.arg, rel, columns)
        return bool(col and (getattr(expr.nulltesttype, "name", "") == "IS_NULL" or not columns[col].get("notnull")))
    if isinstance(expr, (ast.ColumnRef, ast.BooleanTest)):
        if isinstance(expr, ast.BooleanTest) and getattr(expr.booltesttype, "name", "") == "IS_NOT_UNKNOWN":
            return False
        col = _column_name(expr.arg if isinstance(expr, ast.BooleanTest) else expr, rel, columns)
        return bool(col and columns[col].get("typname") == "bool")
    if not isinstance(expr, ast.A_Expr) or not expr.name or len(expr.name) != 1:
        return False
    left, right = ((expr.rexpr, expr.lexpr) if isinstance(expr.lexpr, ast.A_Const) else (expr.lexpr, expr.rexpr))
    op = expr.name[0].sval
    if not _column_name(left, rel, columns):
        return False
    kind = getattr(expr.kind, "name", "")
    if kind == "AEXPR_OP" and op in {"=", "<>", "<", "<=", ">", ">="} and isinstance(right, ast.A_Const):
        return True
    return bool(kind in ("AEXPR_IN", "AEXPR_BETWEEN")
                and isinstance(right, tuple) and all(isinstance(item, ast.A_Const) for item in right))


def _simple_value(expr, rel, columns: dict) -> bool:
    """Simple same-row values. Exclude nested queries, indirection and user-defined calls."""
    if isinstance(expr, ast.A_Const) or _column_name(expr, rel, columns):
        return True
    if isinstance(expr, ast.SQLValueFunction):
        return getattr(expr.op, "name", "") in ("SVFOP_CURRENT_TIMESTAMP", "SVFOP_CURRENT_DATE")
    if isinstance(expr, ast.FuncCall):
        return (tuple(p.sval for p in expr.funcname or ()) in (("now",), ("pg_catalog", "now"))
                and not (expr.args or expr.over or expr.agg_filter or expr.agg_star))
    if isinstance(expr, ast.A_Expr):
        return bool(expr.name and len(expr.name) == 1 and expr.name[0].sval in ("+", "-", "*", "/", "||")
                    and _simple_value(expr.lexpr, rel, columns) and _simple_value(expr.rexpr, rel, columns))
    return False


def _fill_expression(expr, rel, columns: dict) -> bool:
    """Recognize same-row tests and conditional values for first fills only.

    Inspect every branch, including fallbacks. Avoid functions, casts,
    subqueries and operator lookup, including implicit simple-CASE equality.
    """
    if isinstance(expr, ast.A_Const):
        return True
    if isinstance(expr, ast.ColumnRef):
        name = _column_name(expr, rel, columns)
        col = columns.get(name, {}) if name else {}
        kind = col.get("typname")
        return bool(kind in _PLAIN and col.get("typqual") == f"pg_catalog.{kind}")
    if isinstance(expr, (ast.NullTest, ast.BooleanTest)):
        return _fill_expression(expr.arg, rel, columns)
    if isinstance(expr, (ast.BoolExpr, ast.CoalesceExpr)):
        return bool(expr.args) and all(_fill_expression(arg, rel, columns) for arg in expr.args or ())
    if isinstance(expr, ast.CaseExpr) and expr.arg is None and expr.args:
        return ((expr.defresult is None or _fill_expression(expr.defresult, rel, columns))
                and all(_fill_expression(arm.expr, rel, columns) and _fill_expression(arm.result, rel, columns)
                        for arm in expr.args))
    return False


def update_advisories(unit: Unit, profile: dict) -> dict[tuple[int, str], str]:
    """Developer-only warnings for scoped writes and first fills in one file.

    Track only unambiguous target columns across a limited sequence of reviewed
    statements. Anything that could invalidate name resolution, modify the new
    values indirectly or roll back an ADD ends this analysis. Independent risk
    checks still run on the entire file.
    """
    tables = profile.get("tables") or {}
    result: dict[tuple[int, str], str] = {}
    # A column is available for one initialization. Its ADD's commit number
    # distinguishes atomic fills from an intervening standalone COMMIT.
    added: dict[str, dict[str, int]] = {}
    checked: set[str] = set()
    commits = 0
    explicit = False
    for st in unit.statements:
        node = st.node
        if isinstance(node, ast.TransactionStmt):
            if node.kind in (TransactionStmtKind.TRANS_STMT_BEGIN, TransactionStmtKind.TRANS_STMT_START) and st.index == 1:
                explicit = True
                continue
            if node.kind == TransactionStmtKind.TRANS_STMT_COMMIT and not explicit and not node.chain:
                commits += 1
                continue
            break
        if isinstance(node, ast.VacuumStmt) and not node.is_vacuumcmd:
            continue
        if isinstance(node, ast.CommentStmt):
            continue
        if not isinstance(node, (ast.AlterTableStmt, ast.UpdateStmt)) or not node.relation:
            break
        rv = node.relation
        key = f"{rv.schemaname or 'public'}.{rv.relname}"
        table = tables.get(key)
        if (rv.catalogname or not table or not table.get("columns")
                or (not rv.schemaname and sum(t.get("name") == rv.relname for t in tables.values()) != 1)):
            break
        if key not in checked:
            if (any(c.get("generated") for c in table["columns"])
                    or any(i.get("has_expr") or i.get("partial") for i in table.get("indexes", ()))
                    or table_effects(profile, key)):
                break
            checked.add(key)
        columns = {c["name"]: c for c in table["columns"]}
        pending = added.setdefault(key, {})
        if isinstance(node, ast.AlterTableStmt):
            if (getattr(node.objtype, "name", "") != "OBJECT_TABLE" or node.missing_ok or not node.cmds
                    or not all(_empty_column(cmd) for cmd in node.cmds)):
                break
            names = {cmd.def_.colname for cmd in node.cmds}
            if len(names) != len(node.cmds) or names.intersection(columns) or names.intersection(pending):
                break
            pending.update(dict.fromkeys(names, commits))
            continue

        if (not node.targetList or node.withClause or node.fromClause or getattr(node, "returningList", None)
                or getattr(node, "returningClause", None) or any(t.indirection for t in node.targetList)):
            break
        targets = {t.name for t in node.targetList}
        fresh = targets <= pending.keys()
        if len(targets) != len(node.targetList) or not all(
                _simple_value(t.val, rv, columns) or (fresh and _fill_expression(t.val, rv, columns))
                for t in node.targetList):
            break
        visible = {**columns, **dict.fromkeys(pending, {})}
        if node.whereClause and not _filtered(node.whereClause, rv, visible):
            break
        if fresh:
            if unit.tx_mode == "file" or explicit:
                result[st.index, key] = "new-column-initialization"
            elif unit.tx_mode == "written" and all(pending[name] < commits for name in targets):
                result[st.index, key] = "cross-commit-initialization"
            for name in targets:
                del pending[name]
        elif node.whereClause and targets <= columns.keys():
            # Updating a referenced key can also write to child tables (e.g.
            # ON UPDATE CASCADE), even if the twin had no matching child.
            if any(fk.get("ref_table") == key and (not fk.get("ref_cols") or targets.intersection(fk["ref_cols"]))
                   for child in tables.values() for fk in child.get("constraints", ())):
                break
            result[st.index, key] = "scoped-update"
        else:
            break
    return result
