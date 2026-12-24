"""Check the implicit work of a literal INSERT into an existing relation."""
from __future__ import annotations

from pglast import ast, parse_sql
from pglast.parser import ParseError

from .backfill import table_effects
from .sqlsplit import Statement


def _plain_default(text: str) -> bool:
    # Only catalog-provided text is parsed. Never copy an expression into the proposal.
    try:
        stmt, = parse_sql("SELECT " + text)
        if not isinstance(stmt.stmt, ast.SelectStmt) or not stmt.stmt.targetList:
            return False
        projection, = stmt.stmt.targetList
        expr = projection.val
        while isinstance(expr, ast.TypeCast):
            expr = expr.arg
        if isinstance(expr, (ast.A_Const, ast.SQLValueFunction)):
            return True
        if not isinstance(expr, ast.FuncCall) or not expr.funcname:
            return False
        path = [v.sval for v in expr.funcname or ()]
        if path[:-1] not in ([], ["pg_catalog"]):
            return False
        if path[-1] in {"now", "gen_random_uuid", "clock_timestamp", "transaction_timestamp"}:
            return not expr.args
        if path[-1] == "nextval" and expr.args and len(expr.args) == 1:
            arg = expr.args[0]
            if (isinstance(arg, ast.TypeCast) and arg.typeName and arg.typeName.names
                    and arg.typeName.names[-1].sval == "regclass"):
                arg = arg.arg
            return isinstance(arg, ast.A_Const) and isinstance(arg.val, ast.String)
    except (ParseError, ValueError, TypeError, AttributeError, IndexError):
        pass
    return False


def review_append(statements: list[Statement], profile: dict) -> Statement | None:
    """Return the first append with unmodeled side effects, before running any SQL."""
    cleared: set[str] = set()
    for st in statements:
        if not isinstance(st.node, ast.InsertStmt):
            continue
        rv = st.node.relation
        if not rv:
            return st
        key = f"{rv.schemaname or 'public'}.{rv.relname}"
        table = profile["tables"].get(key)
        if table is None or key in cleared:
            # Only an unconditional, independently checked CREATE can introduce
            # a target without a profile. No agent statement can add a trigger.
            continue
        if table_effects(profile, key):
            return st
        for col in table["columns"]:
            if col.get("generated") or (col.get("default") and not _plain_default(col["default"])):
                return st
            if col.get("typqual") and not col["typqual"].startswith("pg_catalog."):
                return st
        if any(ix.get("has_expr") or ix.get("partial") for ix in table.get("indexes", ())):
            return st
        cleared.add(key)
    return None
