"""What the migration itself asserts about existing data.

A statement such as ``ADD FOREIGN KEY (product_id) REFERENCES products`` only succeeds in
production if every existing row already satisfies it. Planner statistics cannot show
relationships between tables, so a twin generated from statistics alone would fail such a
statement for a reason that has nothing to do with production. lockcast therefore reads the
new foreign keys and unique keys out of the migration and generates the twin to satisfy them,
says so in the report, and, where statistics can contradict the assertion (duplicate values
in a column about to become unique, child values outside the parent's key range), says that
instead.
"""
from __future__ import annotations


from pglast import ast
from pglast.enums import ConstrType

from .sqlsplit import Statement


def _resolve(tables: dict, rv) -> str | None:
    if rv is None:
        return None
    if rv.schemaname:
        key = f"{rv.schemaname}.{rv.relname}"
        return key if key in tables else None
    key = f"public.{rv.relname}"
    if key in tables:
        return key
    hits = [k for k, t in tables.items() if t["name"] == rv.relname]
    return hits[0] if len(hits) == 1 else None


def _colrefs(node) -> set[str]:
    """Plain column names referenced anywhere inside an expression node (v10)."""
    out: set[str] = set()
    if isinstance(node, ast.ColumnRef):
        f = [x.sval for x in node.fields if isinstance(x, ast.String)]
        if f:
            out.add(f[-1])
        return out
    if isinstance(node, (list, tuple)):
        for x in node:
            out |= _colrefs(x)
        return out
    if isinstance(node, ast.Node):
        for attr in node:
            out |= _colrefs(getattr(node, attr))
    return out


def _names(nodes) -> list[str]:
    out = []
    for n in nodes or ():
        v = getattr(n, "sval", None)
        if v is None:
            return []
        out.append(v)
    return out


def _pk_cols(t: dict) -> list[str]:
    for k in t["constraints"]:
        if k["type"] == "p":
            return list(k["cols"])
    return []


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def apply(profile: dict, statement_lists: list[list[Statement]]) -> tuple[dict, list[dict]]:
    """Return (profile copy with the migration's asserted keys added, notes for the report)."""
    tables = profile["tables"]
    prof = dict(profile)
    prof["tables"] = dict(tables)
    notes: list[dict] = []
    touched: set[str] = set()

    def editable(key: str) -> dict:
        if key not in touched:
            t = dict(prof["tables"][key])
            t["constraints"] = list(t["constraints"])
            t["indexes"] = list(t["indexes"])
            prof["tables"][key] = t
            touched.add(key)
        return prof["tables"][key]

    def col(t: dict, name: str) -> dict | None:
        return next((c for c in t["columns"] if c["name"] == name), None)

    def add_unique(key: str, cols: list[str], line: int, what: str):
        t = prof["tables"][key]
        if not cols or any(col(t, c) is None for c in cols):
            return
        if any(ix["unique"] and set(ix["cols"]) <= set(cols) and ix["cols"] for ix in t["indexes"]):
            return
        if len(cols) == 1:
            c = col(t, cols[0])
            nd = c["stats"].get("n_distinct")
            rows = max(t["rows"], 0)
            if nd is not None and rows > 1 and not (nd == -1 or nd >= rows):
                distinct = -nd * rows if nd < 0 else nd
                notes.append({"level": "warn", "code": "duplicates-in-statistics", "line": line, "table": key,
                              "message": f"{what} on {key}({cols[0]}): planner statistics count about "
                                         f"{int(distinct):,} distinct values in {int(rows):,} rows, so duplicates "
                                         "exist and the statement is expected to fail."})
                return
        editable(key)["indexes"].append({"name": f"(asserted by line {line})", "bytes": 0, "unique": True,
                                         "primary": False, "valid": True, "def": "", "method": "btree",
                                         "cols": list(cols), "partial": False, "has_expr": False, "virtual": True})
        notes.append({"level": "info", "code": "assumed-unique", "line": line, "table": key,
                      "message": f"twin rows were generated unique on {key}({', '.join(cols)}) because the migration "
                                 "requires it; statistics cannot confirm that production rows are."})

    def add_fk(key: str, cols: list[str], parent: str, pcols: list[str], line: int):
        t, p = prof["tables"][key], prof["tables"][parent]
        pcols = pcols or _pk_cols(p)
        if not cols or len(cols) != len(pcols) or any(col(t, c) is None for c in cols):
            return
        if any(k["type"] == "f" and k["cols"] == cols and k["ref_table"] == parent for k in t["constraints"]):
            return
        if len(cols) == 1:
            ch, pa = col(t, cols[0])["stats"].get("hist"), (col(p, pcols[0]) or {"stats": {}})["stats"].get("hist")
            if ch and pa:
                c_lo, c_hi, p_lo, p_hi = _num(ch[0]), _num(ch[-1]), _num(pa[0]), _num(pa[-1])
                if None not in (c_lo, c_hi, p_lo, p_hi) and (c_hi > p_hi * 1.001 + 1 or c_lo < p_lo - abs(p_lo) * 0.001 - 1):
                    notes.append({"level": "warn", "code": "orphans-in-statistics", "line": line, "table": key,
                                  "message": f"new foreign key {key}({cols[0]}) -> {parent}({pcols[0]}): statistics "
                                             f"show child values from {ch[0]} to {ch[-1]} but parent keys only from "
                                             f"{pa[0]} to {pa[-1]}; rows without a parent would make it fail."})
        editable(key)["constraints"].append({"name": f"(asserted by line {line})", "type": "f", "validated": True,
                                             "def": "", "cols": list(cols), "ref_table": parent,
                                             "ref_cols": list(pcols), "virtual": True})
        notes.append({"level": "info", "code": "assumed-referential", "line": line, "table": key,
                      "message": f"twin rows were generated so that {key}({', '.join(cols)}) references existing rows "
                                 f"of {parent}; statistics cannot confirm that production rows do."})

    def from_constraint(key: str, con, line: int):
        if not isinstance(con, ast.Constraint):
            return
        if con.contype == ConstrType.CONSTR_FOREIGN:
            parent = _resolve(prof["tables"], con.pktable)
            if parent:
                add_fk(key, _names(con.fk_attrs), parent, _names(con.pk_attrs), line)
        elif con.contype in (ConstrType.CONSTR_UNIQUE, ConstrType.CONSTR_PRIMARY) and not con.indexname:
            add_unique(key, _names(con.keys), line, "PRIMARY KEY" if con.contype == ConstrType.CONSTR_PRIMARY else "UNIQUE")

    for statements in statement_lists:
        for st in statements:
            node = st.node
            if isinstance(node, ast.AlterTableStmt):
                key = _resolve(prof["tables"], node.relation)
                if not key:
                    continue
                for cmd in node.cmds or ():
                    from_constraint(key, getattr(cmd, "def_", None), st.line)
            elif isinstance(node, ast.IndexStmt) and node.unique:
                key = _resolve(prof["tables"], node.relation)
                if not key:
                    continue
                cols = []
                for p in node.indexParams or ():
                    if getattr(p, "name", None) and not getattr(p, "expr", None):
                        cols.append(p.name)
                    elif getattr(p, "expr", None) is not None and len(_colrefs(p.expr)) == 1:
                        # v10: expression key over one column (lower(ref), left(x, 6), ...): generate the column itself
                        # unique so synthetic data cannot collide where production may not (round-1 dev:
                        # UNIQUE (lower(external_ref)) failed on the twin but succeeds on production). Whether
                        # production really is unique is decided by the read-only duplicate probe, not by the twin.
                        cols.append(next(iter(_colrefs(p.expr))))
                    else:
                        cols = []
                        break
                if cols:
                    # partial unique index: rows unique over the whole table also satisfy the predicate (v10)
                    add_unique(key, list(dict.fromkeys(cols)), st.line, "unique index")
    return prof, notes
