"""Generate valid keys for narrow, non-destructive trials on partitioned tables.

All metadata queries here use the scratch connection. The proposal has
already passed agent admission. This module neither grants approval nor
removes warnings from a trial.
"""
from __future__ import annotations

from pglast import ast, parse_sql
from psycopg import sql

from .sqlsplit import quote_ident


def trial_profile(profile: dict, statements: list, verified: bool) -> dict:
    """Mark the one partition family this trial can populate deliberately.

    Keep the original population path for writes, mixed batches, constraints,
    transformations and unsupported shapes. For aggregate reads require a
    verified schema before replacing the original sampling distribution.
    """
    if len(statements) != 1:
        return profile
    node = statements[0].node
    if isinstance(node, ast.SelectStmt):
        if (node.withClause or node.intoClause or node.lockingClause or not node.fromClause or len(node.fromClause) != 1
                or not isinstance(node.fromClause[0], ast.RangeVar) or not node.targetList):
            return profile
        if not verified and not all(isinstance(col.val, ast.ColumnRef) for col in node.targetList):
            return profile
        rel = node.fromClause[0]
    elif isinstance(node, ast.AlterTableStmt):
        if (not node.cmds or node.missing_ok or not node.relation or not node.objtype
                or node.objtype.name != "OBJECT_TABLE"):
            return profile
        for cmd in node.cmds:
            col = cmd.def_
            if (cmd.subtype.name != "AT_AddColumn" or cmd.missing_ok or not isinstance(col, ast.ColumnDef)
                    or col.raw_default or col.generated not in ("", "\x00", None)
                    or col.identity not in ("", "\x00", None) or col.is_not_null
                    or any(c.contype.name != "CONSTR_NULL" for c in col.constraints or ())):
                return profile
        rel = node.relation
    elif isinstance(node, ast.IndexStmt):
        if not node.relation or node.unique or node.whereClause or node.excludeOpNames or node.isconstraint:
            return profile
        rel = node.relation
    else:
        return profile
    tables = profile["tables"]
    key = f"{rel.schemaname or 'public'}.{rel.relname}"
    table = tables.get(key) or {}
    parent = table.get("partition_of") if table.get("is_partition") else key
    top = tables.get(parent) or {}
    if top.get("kind") != "p" or top.get("is_partition"):
        return profile
    leaves = {k for k, t in tables.items() if t.get("partition_of") == parent}
    if not leaves or any(not tables[k].get("is_partition") or tables[k].get("kind") != "r" for k in leaves):
        return profile
    return {**profile, "tables": {k: dict(t, _lc_seed_parent=parent) if k in leaves else t for k, t in tables.items()}}


_METADATA = """
SELECT pt.partstrat::text, a.attname, tp.typname, pt.partrelid::oid,
       pg_catalog.pg_get_expr(c.relpartbound, c.oid)
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_inherits h ON h.inhrelid = c.oid
JOIN pg_catalog.pg_partitioned_table pt ON pt.partrelid = h.inhparent
JOIN pg_catalog.pg_attribute a ON a.attrelid = pt.partrelid AND pt.partattrs[0] = a.attnum
JOIN pg_catalog.pg_type tp ON tp.oid = a.atttypid
WHERE c.oid = %s::pg_catalog.regclass AND c.relkind = 'r' AND c.relispartition
  AND pt.partnatts = 1 AND pt.partexprs IS NULL AND tp.typnamespace = 'pg_catalog'::pg_catalog.regnamespace
  AND pt.partrelid = %s::pg_catalog.regclass
"""
_INT = {"int2", "int4", "int8"}
_TIME = {"date", "timestamp", "timestamptz"}
_TEXT = {"text", "varchar", "bpchar"}
_SUPPORTED = _INT | _TIME | _TEXT | {"uuid", "bool", "numeric"}


def _constant(conn, datum, typ):
    """Only parser literals, bound as quoted values. Never interpolate dump expressions."""
    if not isinstance(datum, ast.A_Const):
        raise ValueError("Unsupported partition value")
    val = datum.val
    if datum.isnull:
        raw = None
    elif isinstance(val, ast.String):
        raw = val.sval
    elif isinstance(val, ast.Integer):
        raw = val.ival
    elif isinstance(val, ast.Float):
        raw = val.fval
    elif isinstance(val, ast.Boolean):
        raw = val.boolval
    else:
        raise ValueError("Unsupported partition literal")
    return f"({sql.Literal(raw).as_string(conn)})::pg_catalog.{typ}"


def _range_key(conn, spec, typ, n: int):
    if len(spec.lowerdatums) != 1 or len(spec.upperdatums) != 1:
        return None
    lo, hi = spec.lowerdatums[0], spec.upperdatums[0]
    lower = _constant(conn, lo, typ) if isinstance(lo, ast.A_Const) else None
    upper = _constant(conn, hi, typ) if isinstance(hi, ast.A_Const) else None
    if typ in _INT | {"numeric"}:
        if lower and upper:
            # Numeric arithmetic avoids overflowing near an integer type's extremes.
            delta = f"(({upper})::numeric - ({lower})::numeric)"
            step = f"floor((i-1)::numeric * {delta} / {n})" if typ in _INT else f"((i-1)::numeric * {delta} / {n})"
            return f"(({lower})::numeric + {step})::pg_catalog.{typ}"
        if lower:
            return f"({lower} + (i-1))::pg_catalog.{typ}"
        if upper:
            return f"({upper} - i)::pg_catalog.{typ}"
        return f"i::pg_catalog.{typ}"
    if typ in _TIME:
        unit = "1" if typ == "date" else "interval '1 microsecond'"
        if lower and upper:
            if typ == "date":
                return f"({lower} + floor((i-1)::numeric * ({upper} - {lower}) / {n})::integer)"
            return f"({lower} + ({upper} - {lower}) * ((i-1)::double precision / {n}))"
        if lower:
            return f"({lower} + (i-1)::integer * {unit})"
        if upper:
            return f"({upper} - i::integer * {unit})"
    return lower


def _hash_source(spec, typ, oid: int, n: int):
    mod, rem = int(spec.modulus), int(spec.remainder)
    if not 0 <= rem < mod <= 1024:
        return None
    if typ in _INT | {"numeric"}:
        value = f"g::pg_catalog.{typ}"
    elif typ in {"text", "varchar"}:
        value = f"('lc-' || g::text)::pg_catalog.{typ}"
    elif typ == "uuid":
        value = "pg_catalog.md5(g::text)::uuid"
    elif typ == "date":
        value = "date '2000-01-01' + g::integer"
    else:
        return None
    # Let this PostgreSQL version decide exactly where candidates belong.
    # A truncated search must report shortfall, never accept approximate counts.
    end = min(32767 if typ == "int2" else 50_000_000, (3 * n + 64) * mod)
    return (f"SELECT row_number() OVER () AS i, {value} AS part_key "
            f"FROM (SELECT pg_catalog.generate_series(1::bigint, {end}::bigint) AS g) candidates "
            f"WHERE pg_catalog.satisfies_hash_partition({oid}::oid, {mod}, {rem}, {value}) LIMIT {n}")


def leaf_insert(conn, synth, parent: dict) -> str | None:
    """Build one direct leaf INSERT or fall back to the original generator.

    Native leaf constraints still validate every generated key. All other
    columns use the same statistical generators as ordinary tables.
    """
    top = f'{quote_ident(parent["schema"])}.{quote_ident(parent["name"])}'
    meta = conn.execute(_METADATA, (synth.qname, top)).fetchone()
    if not meta:
        return None
    kind, name, typ, oid, bound = meta
    if (typ not in _SUPPORTED or not bound or name not in synth.cols or name in synth.fk_of
            or not synth.cols[name].include or not synth.n):
        return None
    from pglast.parser import ParseError

    try:
        parsed = parse_sql("CREATE TABLE lc_leaf PARTITION OF lc_parent " + bound)
        if len(parsed) != 1 or not isinstance(parsed[0].stmt, ast.CreateStmt):
            return None
        spec = parsed[0].stmt.partbound
        if not spec or spec.is_default or spec.strategy != kind:
            return None
        n = int(synth.n)
        if kind == "h":
            source = _hash_source(spec, typ, int(oid), n)
            if not source:
                return None
        else:
            if kind == "l" and spec.listdatums:
                vals = [_constant(conn, item, typ) for item in spec.listdatums]
                key = f"(ARRAY[{','.join(vals)}])[1 + ((i-1) % {len(vals)})::integer]"
            elif kind == "r":
                key = _range_key(conn, spec, typ, n)
            else:
                return None
            if not key:
                return None
            source = f"SELECT i, {key} AS part_key FROM pg_catalog.generate_series(1::bigint,{n}::bigint) AS g(i)"
    except (ParseError, ValueError, TypeError, AttributeError):
        return None
    cols = [c for c in synth.cols.values() if c.include and (c.name == name or c._fn is not None)]
    names = ", ".join(quote_ident(c.name) for c in cols)
    expressions = ", ".join("lc_r.part_key" if c.name == name else c.expr("lc_r.i") for c in cols)
    return (f"INSERT INTO {synth.qname} ({names}) OVERRIDING SYSTEM VALUE "
            f"SELECT {expressions} FROM ({source}) lc_r")
