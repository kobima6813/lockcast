"""Undo ALTER TYPE ... ADD VALUE by rebuilding the enum. Postgres cannot drop an enum label."""
from __future__ import annotations


def undo_add_value_sql(type_name: str, drop_label: str, keep_labels: list[str] | None = None,
                       schema: str = "public") -> str:
    """SQL that restores `type_name` to `keep_labels` (must not include drop_label).

    Columns using the type are recast via text. This rewrites those tables; it is the only
    supported way to remove a value.
    """
    typ = type_name if "." in type_name else f"{schema}.{type_name}"
    bare = typ.split(".")[-1]
    if keep_labels is None:
        raise ValueError("keep_labels is required")
    if drop_label in keep_labels:
        raise ValueError(f"{drop_label!r} is in keep_labels")
    labels = ", ".join("'" + lab.replace("'", "''") + "'" for lab in keep_labels)
    old = f"{bare}_old_lockcast"
    # recast every user column of this type
    return f"""
ALTER TYPE {typ} RENAME TO {old};
CREATE TYPE {typ} AS ENUM ({labels});
DO $lockcast_enum$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT n.nspname, c.relname, a.attname
    FROM pg_attribute a
    JOIN pg_class c ON c.oid = a.attrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_type t ON t.oid = a.atttypid
    JOIN pg_namespace tn ON tn.oid = t.typnamespace
    WHERE a.attnum > 0 AND NOT a.attisdropped
      AND c.relkind IN ('r', 'm')
      AND tn.nspname = split_part('{typ}', '.', 1)
      AND t.typname = '{old}'
  LOOP
    EXECUTE format(
      'ALTER TABLE %I.%I ALTER COLUMN %I TYPE {typ} USING %I::text::{typ}',
      r.nspname, r.relname, r.attname, r.attname);
  END LOOP;
END
$lockcast_enum$;
DROP TYPE {schema}.{old};
""".strip() + "\n"
