"""Compare the profiled DDL with a current, operator-selected database.

Only fixed, read-only metadata commands run on the source. The proposal and
scratch connection never enter this module. Each verification takes a fresh
snapshot, including on consecutive requests to a long-lived MCP server.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re

from .pgconn import connect, scalar
from .profile import _as_text, dump_schema

# pg_dump adds an unpredictable guard to the outer frame of each section.
# Never normalize SQL, including guard-like lines inside routine bodies.
_HEAD = re.compile(r"\A--\n-- PostgreSQL database dump\n--\n\n\\restrict ([a-zA-Z0-9]+)\n")
_TAIL = re.compile(r"\n--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict ([a-zA-Z0-9]+)\n+\Z")


def _stable(ddl: str) -> str:
    if not ddl.strip():
        raise ValueError("Missing schema section")
    head, tail = _HEAD.search(ddl), _TAIL.search(ddl)
    if not head and not tail:
        return ddl  # older pg_dump
    if not head or not tail or head[1] != tail[1]:
        raise ValueError("Incomplete schema dump")
    return ddl[:head.start(1)] + ddl[head.end(1):tail.start(1)] + ddl[tail.end(1):]


def matches(profile: dict, dsn: str, pg_dump: str) -> bool:
    """Reuse the profile collector's exact dump options and one consistent snapshot."""
    with connect(dsn, app="lockcast-schema", connect_timeout=5) as conn:
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.execute("SET LOCAL search_path = pg_catalog")
        conn.execute("SET LOCAL statement_timeout = '10s'")
        if (_as_text(scalar(conn, "SELECT current_database()")) != profile["database"]
                or int(scalar(conn, "SHOW server_version_num")) // 10000 != int(profile["server_version_num"]) // 10000):
            return False
        snapshot = _as_text(scalar(conn, "SELECT pg_export_snapshot()"))
        if not snapshot:
            raise ValueError("No database snapshot")
        for section in ("pre-data", "post-data"):
            saved = _stable(profile["schema"][section.replace("-", "_")])
            live = dump_schema(dsn, section, pg_dump, timeout=60, snapshot=snapshot)
            if saved != _stable(live):
                return False
        return True


class SchemaReview:
    """Per-request state. Do not put connection details in an agent response."""

    def __init__(self, profile: dict, dsn: str | None, required: bool, pg_dump: str):
        self._profile = profile
        self._dsn = dsn
        self._pg_dump = pg_dump
        self.required = required or dsn is not None
        self.status = "skipped" if self.required else "not-configured"
        self.checked_at: str | None = None

    def verify(self) -> bool:
        if not self.required:
            return True
        self.status = "unavailable"
        self.checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            if self._dsn and self._dsn.strip():
                same = matches(self._profile, self._dsn, self._pg_dump)
                self.status = "verified" if same else "changed"
        except Exception:
            # A failed login, missing utility or incomplete dump cannot grant approval.
            # pg_dump and libpq diagnostics can contain connection details.
            return False
        return self.status == "verified"

    def annotate(self, result: dict) -> dict:
        created = self._profile.get("created_at")
        messages = {
            "verified": "The profiled schema matched the live schema at the recorded snapshot.",
            "changed": "Database or schema changed. Stop, regenerate the trusted profile and review the migration again.",
            "skipped": "The proposal stopped before live schema verification. The profile was not verified against the database.",
            "not-configured": "The profile was not verified against the live database. Schema changes may be missing.",
            "unavailable": "The profile could not be verified against the live database. Check the operator connection and pg_dump.",
        }
        message = f"Profile created at {created or 'unknown time'}. " + messages[self.status]
        result["profile_created_at"] = created
        result["schema_check"] = {"status": self.status, "verified": self.status == "verified",
                                  "checked_at": self.checked_at, "required": self.required, "message": message}
        if self.status in ("changed", "unavailable") or (
                self.required and self.status != "verified" and result.get("decision") == "allow"):
            result.update(decision="block", reason_code="schema-" + self.status,
                          next_step=message, alternative=None)
            if result["verdict"] not in ("fails", "dangerous", "error"):
                result["verdict"] = "unverified"
        elif self.status != "verified":
            result["next_step"] += " " + message
        return result
