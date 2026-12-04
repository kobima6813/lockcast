"""Compare what two migrations leave behind: schema and data.

Used to prove that a suggested safe rewrite ends in the same place as the original migration.
"""
from __future__ import annotations

import hashlib

from .pgconn import fetchall
from .sqlsplit import quote_ident

_SKIP = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast' AND n.nspname !~ '^pg_temp'"

_QUERIES = {
    "relations": f"""
        SELECT n.nspname || '.' || c.relname, c.relkind::text, c.relpersistence::text,
               coalesce(array_to_string(c.reloptions, ','), '')
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'm', 'v', 'S') AND {_SKIP}""",
    "columns": f"""
        SELECT n.nspname || '.' || c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               coalesce(pg_get_expr(d.adbin, d.adrelid), ''), a.attidentity::text, a.attgenerated::text
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'm', 'v') AND {_SKIP}""",
    "column_order": f"""
        SELECT n.nspname || '.' || c.relname,
               string_agg(a.attname, ',' ORDER BY a.attnum)
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'm') AND {_SKIP}
        GROUP BY 1""",
    "constraints": f"""
        SELECT n.nspname || '.' || c.relname, k.conname, k.contype::text, pg_get_constraintdef(k.oid), k.convalidated
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE {_SKIP}""",
    "indexes": f"""
        SELECT n.nspname || '.' || c.relname, ic.relname, pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready,
               i.indisunique, i.indisprimary
        FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid JOIN pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE {_SKIP}""",
    "triggers": f"""
        SELECT n.nspname || '.' || c.relname, t.tgname, pg_get_triggerdef(t.oid), t.tgenabled::text
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE NOT t.tgisinternal AND {_SKIP}""",
    "views": f"""
        SELECT n.nspname || '.' || c.relname, pg_get_viewdef(c.oid)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('v', 'm') AND {_SKIP}""",
    "functions": f"""
        SELECT n.nspname || '.' || p.proname, pg_get_function_identity_arguments(p.oid), md5(p.prosrc)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE {_SKIP} AND n.nspname <> '_lockcast'""",
    "enums": """
        SELECT n.nspname || '.' || t.typname, string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder)
        FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid JOIN pg_namespace n ON n.oid = t.typnamespace
        GROUP BY 1""",
}


def schema_fingerprint(conn) -> dict[str, list[tuple]]:
    saved = fetchall(conn, "SHOW search_path")[0][0]
    conn.execute("SET search_path = pg_catalog")
    try:
        out = {}
        for name, q in _QUERIES.items():
            out[name] = sorted(tuple("" if v is None else v for v in row) for row in fetchall(conn, q))
        return out
    finally:
        conn.execute(f"SET search_path = {saved}" if saved else "RESET search_path")


def fingerprint_hash(fp: dict[str, list[tuple]], ignore: tuple[str, ...] = ("column_order",)) -> str:
    h = hashlib.sha1()
    for name in sorted(fp):
        if name in ignore:
            continue
        h.update(name.encode())
        for row in fp[name]:
            h.update(repr(row).encode())
    return h.hexdigest()


def diff_fingerprints(a: dict, b: dict, ignore: tuple[str, ...] = ("column_order",)) -> list[str]:
    """Human-readable differences; empty when the two schemas are the same."""
    out = []
    for name in sorted(set(a) | set(b)):
        if name in ignore:
            continue
        sa, sb = set(a.get(name, [])), set(b.get(name, []))
        for row in sorted(sa - sb):
            out.append(f"only in original  [{name}] " + " | ".join(str(x) for x in row))
        for row in sorted(sb - sa):
            out.append(f"only in rewrite   [{name}] " + " | ".join(str(x) for x in row))
    return out


def data_digest(conn, tables: list[str]) -> dict[str, dict]:
    """Order-independent per-column digests, so two tables can be compared without sorting them."""
    out = {}
    for key in tables:
        schema, name = key.split(".", 1)
        q = f"{quote_ident(schema)}.{quote_ident(name)}"
        try:
            cols = [r[0] for r in fetchall(conn, """
                SELECT a.attname FROM pg_attribute a
                WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attname""", (q,))]
        except Exception:
            conn.rollback() if not conn.autocommit else None
            continue
        if not cols:
            continue
        parts = ", ".join(
            f"coalesce(sum(hashtextextended({quote_ident(c)}::text, 0)::numeric), 0)::text" for c in cols)
        row = fetchall(conn, f"SELECT count(*), {parts} FROM {q}")[0]
        out[key] = {"rows": int(row[0]), "columns": dict(zip(cols, row[1:]))}
    return out


def diff_data(a: dict, b: dict) -> list[str]:
    out = []
    for key in sorted(set(a) & set(b)):
        if a[key]["rows"] != b[key]["rows"]:
            out.append(f"{key}: {a[key]['rows']} rows after the original, {b[key]['rows']} after the rewrite")
            continue
        for col in sorted(set(a[key]["columns"]) | set(b[key]["columns"])):
            if a[key]["columns"].get(col) != b[key]["columns"].get(col):
                out.append(f"{key}.{col}: values differ")
    return out
