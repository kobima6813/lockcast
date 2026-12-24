"""Compare profiled column domains with ALTER TYPE, without evaluating casts."""
from __future__ import annotations

import re
from dataclasses import dataclass

from pglast import ast

# Only built-in names and literal integer modifiers can form candidate DDL.
_INTS = {"int2": 5, "int4": 10, "int8": 19}
_CLOCK = {"time", "timetz", "timestamp", "timestamptz"}
_TYPES = set(_INTS) | _CLOCK | {"float4", "float8", "date", "numeric", "text", "varchar", "bpchar", "bit", "varbit"}
_ALIASES = {
    "smallint": "int2", "integer": "int4", "int": "int4", "bigint": "int8",
    "real": "float4", "double precision": "float8", "decimal": "numeric",
    "character varying": "varchar", "character": "bpchar", "char": "bpchar", "bit varying": "varbit",
    "time with time zone": "timetz", "timestamp with time zone": "timestamptz",
    "time without time zone": "time", "timestamp without time zone": "timestamp",
}


@dataclass(frozen=True)
class _Type:
    name: str
    mods: tuple[int, ...]

    @property
    def sql(self) -> str:
        suffix = "(" + ", ".join(map(str, self.mods)) + ")" if self.mods else ""
        return f"pg_catalog.{self.name}{suffix}"


def _source(col: dict) -> _Type | None:
    # format_type from the profile renders even varchar(n) and numeric(p,s)
    # with their modifiers. A domain with a similar name is not a built-in.
    if col.get("typqual") and not col["typqual"].startswith("pg_catalog."):
        return None
    fmt = col.get("type") or col.get("typname") or ""
    base = re.sub(r"\([^)]*\)", "", fmt).lower().strip()
    name = col.get("typname") or _ALIASES.get(base, base)
    if name not in _TYPES:
        return None
    mods = re.search(r"\(([-0-9, ]+)\)", fmt)
    if mods:
        return _Type(name, tuple(int(x) for x in mods[1].split(",")))
    # Older or minimal profiles may only carry atttypmod. For character
    # types the catalog modifier includes four bytes of varlena overhead.
    if name in ("varchar", "bpchar") and (col.get("typmod") or 0) > 4:
        return _Type(name, (col["typmod"] - 4,))
    return _Type(name, ())


def _target(node) -> _Type | None:
    parts = tuple(n.sval for n in node.names or ())
    if not parts or parts[:-1] not in ((), ("pg_catalog",)) or node.arrayBounds or parts[-1] not in _TYPES:
        return None
    mods = node.typmods or ()
    if any(not isinstance(m, ast.A_Const) or not isinstance(m.val, ast.Integer) for m in mods):
        return None
    return _Type(parts[-1], tuple(m.val.ival for m in mods))


def _preserves(old: _Type, new: _Type) -> bool | None:
    """True for known widenings, False for possible range/precision loss, None otherwise."""
    a, b = old.name, new.name
    if a in _INTS and b in _INTS:
        return _INTS[b] >= _INTS[a]
    if a in ("float4", "float8") and b in ("float4", "float8"):
        return a == b or b == "float8"
    if a in ("text", "varchar") and b in ("text", "varchar"):
        return not new.mods or bool(old.mods and new.mods[0] >= old.mods[0])
    if a == b == "varbit":
        return not new.mods or bool(old.mods and new.mods[0] >= old.mods[0])
    if a == b and a in ("bpchar", "bit"):
        return old.mods == new.mods
    if a == b and a in _CLOCK:
        return (new.mods or (6,))[0] >= (old.mods or (6,))[0]
    if a in ("timestamp", "timestamptz", "timetz") and b in _CLOCK | {"date"}:
        return False
    if (a in _INTS or a == "numeric") and b == "numeric":
        if not new.mods:
            return True
        if a == "numeric" and not old.mods:
            return False
        p, s = ((old.mods + (0,))[:2] if a == "numeric" else (_INTS[a], 0))
        q, t = (new.mods + (0,))[:2]
        return q - t >= p - s and t >= s
    if a in ("numeric", "float4", "float8") and b in _INTS:
        return False
    if b in ("varchar", "bpchar", "bit", "varbit") and new.mods:
        return False
    return True if old == new else None


def check_type(cmd, table: dict) -> tuple[str, str, str | None] | None:
    """Risk code, reason and a type for a nullable staging column, or no finding."""
    col: dict = next((c for c in table.get("columns", ()) if c["name"] == cmd.name), {})
    old = _source(col)
    new = _target(cmd.def_.typeName)
    sql = new.sql if new else None
    description = f"{col.get('type') or col.get('typname') or 'unknown source'} to {sql or 'an unsupported target type'}"
    preserves = _preserves(old, new) if old and new else None
    if preserves is False:
        return "type-narrowing", f"{description} may truncate, round, or reject existing values", sql
    expr = cmd.def_.raw_default
    if expr is not None:
        if isinstance(expr, ast.TypeCast) and new and _target(expr.typeName) == new:
            expr = expr.arg
        if not (isinstance(expr, ast.ColumnRef) and expr.fields and len(expr.fields) == 1 and
                getattr(expr.fields[0], "sval", None) == cmd.name):
            return "using-expression", f"{description} with USING can replace existing values", sql
    if preserves is None:
        return "unknown-conversion", f"{description} could change existing values", sql
    return None
