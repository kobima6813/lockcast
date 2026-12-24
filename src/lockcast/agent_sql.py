"""The agent SQL subset. Accept syntax for rehearsal, never for direct execution.

This is narrower than the developer's check dialect. A trusted profile and
isolated server are still essential. Even a literal INSERT can fire triggers.
"""
from __future__ import annotations

import re

from pglast import ast

from .sqlsplit import Statement

_NODES = {
    "String", "Integer", "Float", "Boolean", "BitString", "RangeVar", "Alias", "ColumnRef",
    "TypeName", "ColumnDef", "TypeCast", "A_Const", "A_Expr", "BoolExpr", "NullTest", "BooleanTest",
    "ResTarget", "AlterTableCmd", "Constraint", "IndexElem", "FuncCall",
}
_TYPES = {
    "bool", "int2", "int4", "int8", "text", "varchar", "bpchar", "float4", "float8", "numeric",
    "date", "time", "timetz", "timestamp", "timestamptz", "interval", "uuid", "bytea", "json", "jsonb",
    "bit", "varbit",
}
_SERIAL = {"serial", "smallserial", "bigserial", "serial2", "serial4", "serial8"}
_ALTER = {
    "AT_AddColumn", "AT_DropColumn", "AT_AlterColumnType", "AT_SetNotNull", "AT_DropNotNull",
    "AT_ColumnDefault", "AT_AddConstraint", "AT_ValidateConstraint",
}
_TIME = {
    "SVFOP_CURRENT_DATE", "SVFOP_CURRENT_TIMESTAMP", "SVFOP_CURRENT_TIMESTAMP_N",
    "SVFOP_CURRENT_TIME", "SVFOP_CURRENT_TIME_N", "SVFOP_LOCALTIME", "SVFOP_LOCALTIME_N",
    "SVFOP_LOCALTIMESTAMP", "SVFOP_LOCALTIMESTAMP_N",
}
_OPS = {"=", "<", ">", "<=", ">=", "<>", "+", "-", "*", "/"}
_READ_OPS = {"~~", "!~~", "~~*", "!~~*", "BETWEEN", "NOT BETWEEN", "BETWEEN SYMMETRIC", "NOT BETWEEN SYMMETRIC"}


def _user_schema(schema: str) -> bool:
    return not schema.startswith("pg_") and schema != "information_schema"


def _known(tables: dict, schema: str, name: str) -> bool:
    table = tables.get(f"{schema}.{name}")
    return bool(_user_schema(schema) and table and table.get("kind") in ("r", "p")
                and table.get("schema") == schema and table.get("name") == name)


def _known_name(tables: dict, parts) -> bool:
    # COMMENT and DROP targets use a list of names rather than a RangeVar.
    return (len(parts) in (1, 2) and all(isinstance(p, ast.String) for p in parts)
            and _known(tables, parts[0].sval if len(parts) == 2 else "public", parts[-1].sval))


def _ordinary_table(root: ast.CreateStmt, tables: dict) -> bool:
    rv = root.relation
    if not rv or not rv.relname:
        return False
    schema = rv.schemaname or "public"
    # Only an unconditional new table can be used as a new target later in
    # this batch. Never infer a pre-existing table's shape from a no-op.
    return bool(rv.relpersistence == "p" and not rv.catalogname and _user_schema(schema)
                and "." not in schema and "." not in rv.relname
                and f"{schema}.{rv.relname}" not in tables
                and not (root.if_not_exists or root.inhRelations or root.partspec or root.partbound
                         or root.ofTypename or root.tablespacename or root.accessMethod or root.options)
                and root.tableElts and all(isinstance(e, (ast.ColumnDef, ast.Constraint)) for e in root.tableElts))


def _literal(expr) -> bool:
    # The generic walk also verifies every cast target and type modifier.
    while isinstance(expr, ast.TypeCast):
        expr = expr.arg
    return isinstance(expr, (ast.A_Const, ast.SetToDefault))


def _append(root: ast.InsertStmt) -> bool:
    if (root.withClause or root.onConflictClause or getattr(root.override, "name", None) != "OVERRIDING_NOT_SET"
            or any(c.indirection for c in root.cols or ())):
        return False
    values = root.selectStmt
    if values is None:  # DEFAULT VALUES
        return True
    return bool(isinstance(values, ast.SelectStmt) and values.valuesLists
                and not (values.withClause or values.sortClause or values.limitCount or values.limitOffset)
                and all(_literal(expr) for row in values.valuesLists for expr in row))


def _constraint(node: ast.Constraint) -> bool:
    if node.options or node.indexspace or node.indexname or node.access_method:
        return False
    kind = getattr(node.contype, "name", None)
    if kind == "CONSTR_FOREIGN":
        # NO ACTION or RESTRICT only. Reaching into other rows via a future
        # cascading or SET action needs more review than adding a check.
        return node.fk_del_action in ("a", "r") and node.fk_upd_action in ("a", "r")
    return kind in {
        "CONSTR_DEFAULT", "CONSTR_NULL", "CONSTR_NOTNULL", "CONSTR_CHECK",
        "CONSTR_PRIMARY", "CONSTR_UNIQUE", "CONSTR_IDENTITY",
    }


def _root_ok(root, tables: dict) -> bool:
    if getattr(root, "returningList", None) or getattr(root, "returningClause", None):
        return False
    if isinstance(root, ast.DropStmt):
        return getattr(root.removeType, "name", None) == "OBJECT_TABLE" and all(_known_name(tables, p) for p in root.objects or ())
    if isinstance(root, ast.CommentStmt):
        if not isinstance(root.object, tuple) or root.objtype is None:
            return False
        if root.objtype.name == "OBJECT_TABLE":
            return _known_name(tables, root.object)
        if root.objtype.name in ("OBJECT_COLUMN", "OBJECT_TABCONSTRAINT"):
            return _known_name(tables, root.object[:-1])
        return False
    if isinstance(root, ast.CreateStmt):
        return _ordinary_table(root, tables)
    if isinstance(root, ast.InsertStmt):
        return _append(root)
    if isinstance(root, ast.AlterTableStmt):
        return getattr(root.objtype, "name", None) == "OBJECT_TABLE" and all(cmd.subtype.name in _ALTER for cmd in root.cmds or ())
    if isinstance(root, ast.IndexStmt):
        if root.accessMethod != "btree" or root.tableSpace or root.options or root.whereClause or not root.relation:
            return False
        # The key-only index timing probe reconstructs plain names.
        names = [root.idxname or "unnamed", root.relation.schemaname or "public", root.relation.relname]
        names.extend(x.name for x in root.indexParams or ())
        return all(name and re.fullmatch(r"[a-z_][a-z0-9_]*", name) for name in names)
    if isinstance(root, ast.RenameStmt):
        return getattr(root.renameType, "name", None) in {"OBJECT_TABLE", "OBJECT_COLUMN"}
    if isinstance(root, ast.SelectStmt):
        # No wildcard projection, SELECT INTO, FOR UPDATE, joins, CTEs or
        # subqueries. Every target and filter is checked by the walk below.
        return bool(root.targetList and len(root.fromClause or ()) <= 1
                    and not (root.intoClause or root.lockingClause or root.withClause))
    return isinstance(root, (ast.TruncateStmt, ast.DeleteStmt, ast.UpdateStmt, ast.LockStmt))


def _function(node: ast.FuncCall, root) -> bool:
    names = [p.sval for p in node.funcname or ()]
    if not names or names[:-1] not in ([], ["pg_catalog"]) or node.func_variadic or node.over:
        return False
    if isinstance(root, (ast.SelectStmt, ast.CreateStmt, ast.AlterTableStmt)) and names[-1] == "now":
        return not (node.args or node.agg_star)
    if not isinstance(root, ast.SelectStmt):
        return False
    if node.agg_star:
        return names[-1] == "count"
    return (names[-1] in {"count", "sum", "avg", "min", "max"} and node.args is not None and len(node.args) == 1
            and isinstance(node.args[0], (ast.ColumnRef, ast.A_Const)))


def _column(ref: ast.ColumnRef, query: ast.SelectStmt, tables: dict) -> bool:
    # PostgreSQL can interpret t.f as a call to f(t) if f is not a column.
    # Qualified references must resolve to a known column of this source.
    if not query.fromClause or not isinstance(query.fromClause[0], ast.RangeVar):
        return False
    rv = query.fromClause[0]
    if rv.alias and rv.alias.colnames:
        return False
    alias = rv.alias.aliasname if rv.alias else rv.relname
    if not ref.fields or not all(isinstance(f, ast.String) for f in ref.fields):
        return False
    names = [f.sval for f in ref.fields]
    if len(names) == 1:
        return names[0] != alias  # exclude a whole-row projection
    schema = rv.schemaname or "public"
    if names[:-1] != [alias] and (rv.alias or names[:-1] != [schema, rv.relname]):
        return False
    table = tables.get(f"{schema}.{rv.relname}", {})
    return any(c.get("name") == names[-1] for c in table.get("columns", ()))


def _child(node, root) -> bool:
    if type(node).__name__ in _NODES:
        return True
    if isinstance(node, ast.SortBy):
        return isinstance(root, ast.SelectStmt) and not node.useOp
    if isinstance(node, ast.SQLValueFunction):
        return (isinstance(root, (ast.SelectStmt, ast.CreateStmt, ast.AlterTableStmt))
                and getattr(node.op, "name", None) in _TIME)
    # Only the exact VALUES node validated by _append, never a subquery.
    return isinstance(root, ast.InsertStmt) and (node is root.selectStmt or isinstance(node, ast.SetToDefault))


def _new_array_column(root, typ: ast.TypeName) -> bool:
    # Compare node identity. A type cast in another expression can have the
    # same shape as the declaration without itself declaring a new column.
    if isinstance(root, ast.CreateStmt):
        definitions = root.tableElts or ()
    elif isinstance(root, ast.AlterTableStmt):
        definitions = tuple(c.def_ for c in root.cmds or () if c.subtype.name == "AT_AddColumn")
    else:
        return False
    return any(isinstance(col, ast.ColumnDef) and col.typeName is typ for col in definitions)


def _permitted(st: Statement, tables: dict) -> bool:
    root = st.node
    # The legacy runner strips pauses from generated backfill loops. Never
    # subject agent input to a textual transformation.
    if "_lc_step" in st.sql or not _root_ok(root, tables):
        return False
    work = [root]
    while work:
        n = work.pop()
        if isinstance(n, (tuple, list)):
            work.extend(n)
            continue
        if not isinstance(n, ast.Node):
            continue
        if n is not root and not _child(n, root):
            return False
        if isinstance(root, ast.SelectStmt) and isinstance(n, ast.ColumnRef) and not _column(n, root, tables):
            return False
        if isinstance(n, ast.RangeVar):
            if isinstance(root, ast.CreateStmt) and n is root.relation:
                continue
            if n.catalogname or not n.relname or not _known(tables, n.schemaname or "public", n.relname):
                return False
        if isinstance(n, ast.TypeName):
            names = [p.sval for p in n.names or ()]
            if not names or names[:-1] not in ([], ["pg_catalog"]) or n.setof or n.pct_type:
                return False
            if n.arrayBounds and (names[-1] not in _TYPES or not _new_array_column(root, n)):
                return False
            if names[-1] not in _TYPES and not (isinstance(root, ast.CreateStmt) and len(names) == 1 and names[0] in _SERIAL):
                return False
            if any(not isinstance(m, ast.A_Const) or not isinstance(m.val, ast.Integer) for m in n.typmods or ()):
                return False
        if isinstance(n, ast.Constraint) and not _constraint(n):
            return False
        if isinstance(n, ast.FuncCall) and not _function(n, root):
            return False
        if isinstance(n, ast.IndexElem) and (not n.name or n.opclass or n.collation):
            return False
        if isinstance(n, ast.A_Expr):
            if not n.name or len(n.name) != 1 or (n.name[0].sval not in _OPS
                    and not (isinstance(root, ast.SelectStmt) and n.name[0].sval in _READ_OPS)):
                return False
        work.extend(getattr(n, field) for field in n)
    return True


def unsupported_statement(statements: list[Statement], tables: dict) -> Statement | None:
    """Validate the complete batch without changing the operator's profile."""
    targets = dict(tables)
    for st in statements:
        if not _permitted(st, targets):
            return st
        if isinstance(st.node, (ast.CreateStmt, ast.AlterTableStmt)):
            rv = st.node.relation
            if not rv:
                return st
            schema = rv.schemaname or "public"
            key = f"{schema}.{rv.relname}"
            if isinstance(st.node, ast.CreateStmt):
                defs = st.node.tableElts or ()
                table: dict = {"schema": schema, "name": rv.relname, "kind": "r"}
            else:
                defs = tuple(c.def_ for c in st.node.cmds or () if c.subtype.name == "AT_AddColumn" and not c.missing_ok)
                table = targets[key]
            added = [{"name": col.colname} for col in defs if isinstance(col, ast.ColumnDef)]
            targets[key] = {**table, "columns": [*table.get("columns", ()), *added]}
    return None
