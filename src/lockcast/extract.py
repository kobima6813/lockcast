"""Pull migration SQL out of Django, Rails, Alembic, Prisma and Flyway artifacts."""
from __future__ import annotations

import os
import re
from pathlib import Path


RUNNERS = ("django", "rails", "alembic", "prisma", "flyway", "sql")


def _comment_runner(text: str) -> str | None:
    m = re.search(r"(?im)^--\s*runner:\s*(\w+)", text)
    return m.group(1).lower() if m else None


def _sql_blocks(pattern: str, text: str, flags=re.S) -> list[str]:
    return [s.strip() for s in re.findall(pattern, text, flags) if s.strip()]


def from_django(text: str, path: str = "") -> str | None:
    """Rendered sqlmigrate output, or RunSQL triples in a Python migration."""
    if re.search(r"(?im)^BEGIN;", text) and re.search(r"(?i)CREATE INDEX|ALTER TABLE|DROP ", text):
        return text
    blocks = _sql_blocks(r"RunSQL\(\s*(?:'''|\"\"\")(.*?)(?:'''|\"\"\")", text)
    if blocks:
        return "\n".join(blocks) + "\n"
    return None


def from_rails(text: str, path: str = "") -> str | None:
    # simpler: execute(<<~SQL ... SQL) and execute "..."
    parts = re.findall(r"execute(?:\s*\()?<<[~-]?SQL\n(.*?)SQL", text, re.S)
    parts += re.findall(r"""execute\s*\(?\s*['\"]([^'\"]+)['\"]""", text)
    # add_index :orders, :created_at  / add_index :orders, [:a, :b], algorithm: :concurrently
    for m in re.finditer(
            r"add_index\s+:(\w+)\s*,\s*(?::(\w+)|\[([^\]]+)\])([^.\n]*)", text):
        table, one, many, rest = m.group(1), m.group(2), m.group(3), m.group(4) or ""
        cols = [one] if one else [c.strip().lstrip(":") for c in many.split(",") if c.strip()]
        conc = " CONCURRENTLY" if re.search(r"concurrent", rest, re.I) else ""
        name = f"index_{table}_on_{'_'.join(cols)}"
        where = ""
        wm = re.search(r"where:\s*['\"]([^'\"]+)['\"]", rest)
        if wm:
            where = f" WHERE {wm.group(1)}"
        unique = " UNIQUE" if re.search(r"unique:\s*true", rest) else ""
        col_list = ", ".join(cols)
        parts.append(f"CREATE{unique} INDEX{conc} {name} ON {table} ({col_list}){where};")
    if parts:
        return "\n".join(p.strip().rstrip(";") + ";" for p in parts if p.strip()) + "\n"
    return None


def from_alembic(text: str, path: str = "") -> str | None:
    parts = re.findall(r"op\.execute\(\s*(?:'''|\"\"\")(.*?)(?:'''|\"\"\")", text, re.S)
    parts += re.findall(r"""op\.execute\(\s*['\"]([^'\"]+)['\"]""", text)
    # op.add_column('t', sa.Column('c', sa.Boolean(), server_default=sa.text('false')))
    for m in re.finditer(
            r"op\.add_column\(\s*['\"](\w+)['\"]\s*,\s*sa\.Column\(\s*['\"](\w+)['\"]\s*,\s*sa\.(\w+)\(\)([^)]*)\)",
            text):
        table, col, typ, rest = m.groups()
        pg = {"Boolean": "boolean", "Integer": "integer", "BigInteger": "bigint",
              "Text": "text", "String": "text", "DateTime": "timestamptz"}.get(typ, typ.lower())
        default = ""
        dm = re.search(r"server_default\s*=\s*sa\.text\(\s*['\"]([^'\"]+)['\"]", rest or "")
        if dm:
            default = f" DEFAULT {dm.group(1)}"
        parts.append(f"ALTER TABLE {table} ADD COLUMN {col} {pg}{default};")
    for m in re.finditer(r"op\.create_check_constraint\(\s*['\"](\w+)['\"]\s*,\s*['\"](\w+)['\"]\s*,\s*['\"]([^'\"]+)['\"]", text):
        name, table, expr = m.groups()
        parts.append(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr});")
    if parts:
        return "\n".join(p.strip() if p.strip().endswith(";") else p.strip() + ";" for p in parts) + "\n"
    return None


def from_prisma(text: str, path: str = "") -> str | None:
    if re.search(r'(?i)ALTER TABLE\s+"', text) or "prisma" in (path or "").lower():
        return text if re.search(r"(?i)ALTER TABLE|CREATE INDEX|DROP |CREATE TABLE", text) else None
    return None


def from_flyway(text: str, path: str = "") -> str | None:
    name = os.path.basename(path or "")
    if re.match(r"[VRU][0-9].*\.sql$", name, re.I) or re.search(r"(?im)^--\s*runner:\s*flyway", text):
        return text
    return None


def extract_sql(path: str, text: str | None = None) -> tuple[str, str]:
    """Return (sql, runner). If nothing matches, the original text is returned as runner 'sql'."""
    if text is None:
        text = Path(path).read_bytes().decode("utf-8-sig", errors="replace")
    tagged = _comment_runner(text)
    lower = path.lower()
    # Raw SQL must never fall through to a language regex: words like
    # execute("...") in a comment or function could hide the rest of the file.
    if lower.endswith(".sql") or path == "<stdin>":
        runner = tagged or ("prisma" if from_prisma(text, path) else "flyway" if from_flyway(text, path) else "sql")
        return text, runner
    # Prefer an explicit tag, then path heuristics, then language extractors.
    order = []
    if tagged in ("django",):
        order.append(("django", from_django))
    if tagged in ("rails",):
        order.append(("rails", from_rails))
    if tagged in ("alembic",):
        order.append(("alembic", from_alembic))
    if tagged in ("prisma",):
        order.append(("prisma", from_prisma))
    if tagged in ("flyway",):
        order.append(("flyway", from_flyway))
    if "/migrations/" in lower.replace("\\", "/") and path.endswith(".py"):
        order.append(("django", from_django) if "alembic" not in lower else ("alembic", from_alembic))
        if "alembic" in lower or "versions" in lower:
            order.append(("alembic", from_alembic))
    if path.endswith(".rb") or "structure.sql" in lower:
        order.append(("rails", from_rails))
    if path.endswith(".sql"):
        order.append(("prisma", from_prisma))
        order.append(("flyway", from_flyway))
    seen = set()
    for name, fn in order:
        if name in seen:
            continue
        seen.add(name)
        got = fn(text, path)
        if got:
            return got, name
    # last chance: language extractors on any file
    for name, fn in (("django", from_django), ("alembic", from_alembic), ("rails", from_rails),
                     ("prisma", from_prisma), ("flyway", from_flyway)):
        if name in seen:
            continue
        got = fn(text, path)
        if got:
            return got, name
    return text, tagged or "sql"


def collect_migration_files(args: list[str]) -> list[tuple[str, str, str]]:
    """Like cli.collect_files, but also walks ORM layouts and returns (path, sql, runner)."""
    import glob
    paths: list[str] = []
    for a in args:
        if os.path.isdir(a):
            paths.extend(sorted(glob.glob(os.path.join(a, "**", "*.sql"), recursive=True)))
            paths.extend(sorted(glob.glob(os.path.join(a, "**", "*.py"), recursive=True)))
            paths.extend(sorted(glob.glob(os.path.join(a, "**", "*.rb"), recursive=True)))
        elif any(ch in a for ch in "*?["):
            paths.extend(sorted(glob.glob(a, recursive=True)))
        else:
            paths.append(a)
    out = []
    for p in paths:
        if os.path.basename(p).startswith("__") or p.endswith(".pyc"):
            continue
        try:
            sql, runner = extract_sql(p)
        except IsADirectoryError:
            continue
        if runner == "sql" and not p.lower().endswith(".sql"):
            continue      # a .py/.rb file that holds no migration SQL (helper module, env.py, __init__)
        if sql.strip():
            out.append((p, sql, runner))
    return out
