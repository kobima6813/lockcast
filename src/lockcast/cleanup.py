"""Failure cleanup for concurrent index builds, kept apart from the build script.

A cancelled or failed ``CREATE INDEX CONCURRENTLY`` / ``REINDEX ... CONCURRENTLY`` can leave an
INVALID index behind (``pg_index.indisvalid = false``). The generated build SQL never drops
anything by name: rerunning it must be harmless, and a name (or a ``_ccnew`` suffix) says nothing
about whether an index is broken, so a name-only DROP can remove a valid index that an earlier
run built (https://www.postgresql.org/docs/17/sql-reindex.html#SQL-REINDEX-CONCURRENTLY).

What is generated here instead:

* ``guard_sql``: after a build, stop the script with an error if an index of that name exists but is
  invalid. ``CREATE INDEX CONCURRENTLY IF NOT EXISTS`` skips an existing index, valid or not, so
  without this a rerun after a failed build would carry on with the broken index in place.
* ``cleanup_sql``: a query that finds only indexes that are really invalid, on the specific table,
  and that no running build is still working on. It is printed as a separate, commented-out section
  at the end of the file, to be run by hand after a failed concurrent build.
"""
from __future__ import annotations

import re

_IDENT = r'(?:"(?:[^"]|"")*"|[A-Za-z_\u0080-\uffff][\w$\u0080-\uffff]*)'
_REL = rf"{_IDENT}(?:\s*\.\s*{_IDENT})?"

CREATE_INDEX = re.compile(
    rf"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?({_IDENT})\s+ON\s+(?:ONLY\s+)?({_REL})",
    re.I)
REINDEX = re.compile(rf"^\s*REINDEX\s+(INDEX|TABLE)\s+CONCURRENTLY\s+({_REL})\s*$", re.I)


def unquote(ident: str) -> str:
    """The name Postgres stores for an identifier as written in SQL."""
    ident = ident.strip()
    if ident.startswith('"') and ident.endswith('"') and len(ident) >= 2:
        return ident[1:-1].replace('""', '"')
    return ident.lower()


def lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def with_if_not_exists(sql: str) -> str:
    """CREATE [UNIQUE] INDEX CONCURRENTLY name ... -> CREATE ... CONCURRENTLY IF NOT EXISTS name ..."""
    m = re.match(rf"(?is)^(\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+)(?!IF\s+NOT\s+EXISTS\b)({_IDENT}\s+ON\b.*)$", sql)
    return f"{m.group(1)}IF NOT EXISTS {m.group(2)}" if m else sql


def build_target(sql: str) -> dict | None:
    """What a build statement leaves behind if it fails: {"kind": "create", "table", "index"} or
    {"kind": "reindex_index" | "reindex_table", "rel"}. None when the statement is neither."""
    m = CREATE_INDEX.match(sql)
    if m:
        return {"kind": "create", "index": unquote(m.group(1)), "table": m.group(2).strip()}
    m = REINDEX.match(sql.strip().rstrip(";"))
    if m:
        return {"kind": "reindex_" + m.group(1).lower(), "rel": m.group(2).strip()}
    return None


_FROM = """FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class tc ON tc.oid = i.indrelid AND tc.relnamespace = ic.relnamespace
JOIN pg_namespace n ON n.oid = ic.relnamespace"""


def _where(t: dict) -> str:
    if t["kind"] == "create":
        return f"i.indrelid = to_regclass({lit(t['table'])})\n  AND ic.relname = {lit(t['index'])}"
    if t["kind"] == "reindex_index":
        base = re.escape(unquote(t["rel"].split(".")[-1]))
        return (f"i.indrelid = (SELECT x.indrelid FROM pg_index x WHERE x.indexrelid = to_regclass({lit(t['rel'])}))\n"
                f"  AND ic.relname ~ {lit('^' + base + '_ccnew[0-9]*$')}")
    return f"i.indrelid = to_regclass({lit(t['rel'])})\n  AND ic.relname ~ '_ccnew[0-9]*$'"


def guard_sql(t: dict) -> str | None:
    """A DO block that raises if the index this build was meant to create exists but is invalid."""
    if t["kind"] != "create":
        return None
    return ("DO $lockcast_guard$\nBEGIN\n"
            f"  IF EXISTS (SELECT 1 {_FROM}\n"
            f"             WHERE {_where(t)}\n"
            "               AND NOT i.indisvalid) THEN\n"
            f"    RAISE EXCEPTION 'index % on % exists but is INVALID: an earlier concurrent build failed. "
            "Run the failure cleanup step at the end of this file, then run the file again', "
            f"{lit(t['index'])}, {lit(t['table'])};\n"
            "  END IF;\nEND\n$lockcast_guard$")


def cleanup_sql(t: dict) -> str:
    """Query that returns one DROP INDEX CONCURRENTLY statement per leftover index, and nothing for a
    valid index or for one that a running build is still using. Run with psql's \\gexec."""
    return ("SELECT format('DROP INDEX CONCURRENTLY %I.%I', n.nspname, ic.relname)\n"
            f"{_FROM}\n"
            f"WHERE {_where(t)}\n"
            "  AND NOT i.indisvalid\n"
            "  AND NOT EXISTS (SELECT 1 FROM pg_stat_progress_create_index p\n"
            "                  WHERE p.index_relid = i.indexrelid AND p.datname = current_database())\n"
            "\\gexec")


def _unique(targets: list[dict]) -> list[dict]:
    seen, uniq = set(), []
    for t in targets:
        key = tuple(sorted(t.items()))
        if key not in seen:
            seen.add(key)
            uniq.append(t)
    return uniq


def cleanup_section(targets: list[dict]) -> list[str]:
    """The failure-cleanup block for the end of a generated file, as comment lines. Nothing in it runs
    when the file is run."""
    uniq = _unique(targets)
    if not uniq:
        return []
    out = ["-- " + "-" * 74,
           "-- FAILURE CLEANUP: a separate step, NOT part of the script above.",
           "-- Everything below is commented out, so running this file never runs it.",
           "-- Use it only after a CONCURRENTLY build above failed or was cancelled, and only once no build",
           "-- of these indexes is still running. A failed concurrent build can leave an INVALID index; a",
           "-- rerun of the script above will then stop with an error that points here.",
           "-- Each query below selects only an index that Postgres itself marks invalid",
           "-- (pg_index.indisvalid = false), on the table named in the build statement. It never selects",
           "-- by name or by a _ccnew suffix alone, and a valid index is never returned.",
           "-- To use it: remove the leading \"-- \", run it with psql (\\gexec runs the DROP INDEX CONCURRENTLY",
           "-- statements it returns), or run the SELECT alone and execute the statements by hand.",
           "-- " + "-" * 74]
    for t in uniq:
        out.append("--")
        out.extend(("-- " + ln).rstrip() for ln in cleanup_sql(t).splitlines())
    return out


def cleanup_script(targets: list[dict]) -> str:
    """The same cleanup, uncommented (to run by hand, and in tests)."""
    return "\n\n".join(cleanup_sql(t) for t in _unique(targets)) + "\n"
