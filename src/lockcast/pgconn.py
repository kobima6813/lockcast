"""Connection helpers."""
from __future__ import annotations

import psycopg
from psycopg import sql as pgsql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

APP = "lockcast"


def connect(dsn: str, autocommit: bool = True, dbname: str | None = None, app: str = APP, **kw):
    params = conninfo_to_dict(dsn)
    if dbname:
        params["dbname"] = dbname
    params.setdefault("application_name", app)
    params.setdefault("connect_timeout", "15")      # an unreachable host must not hang a CI job for minutes
    params.update(kw)
    conn = psycopg.connect(make_conninfo(**params), autocommit=autocommit)
    return conn


def with_dbname(dsn: str, dbname: str) -> str:
    params = conninfo_to_dict(dsn)
    params["dbname"] = dbname
    return make_conninfo(**params)


def dbname_of(dsn: str) -> str:
    return conninfo_to_dict(dsn).get("dbname") or conninfo_to_dict(dsn).get("user") or "postgres"


def ident(name: str):
    return pgsql.Identifier(name)


def qname(schema: str, name: str) -> str:
    from .sqlsplit import quote_ident

    return f"{quote_ident(schema)}.{quote_ident(name)}"


def fetchall(conn, query: str, params=None) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(query, params)
        return cur.fetchall()


def fetchone(conn, query: str, params=None):
    with conn.cursor() as cur:
        cur.execute(query, params)
        return cur.fetchone()


def scalar(conn, query: str, params=None):
    row = fetchone(conn, query, params)
    return row[0] if row else None


def server_version_num(conn) -> int:
    return int(scalar(conn, "SHOW server_version_num"))


def is_connection_loss(exc: BaseException | str, sqlstate: str | None = None) -> bool:
    """True when the Postgres session itself is gone, not when a statement failed."""
    state = sqlstate or (getattr(exc, "sqlstate", None) if not isinstance(exc, str) else None) or ""
    if isinstance(state, bytes):
        state = state.decode("ascii", "replace")
    if state[:2] == "08" or state in {"57P01", "57P02", "57P03", "57P04"}:
        return True
    text = (exc if isinstance(exc, str) else str(exc)).lower()
    return any(n in text for n in (
        "server closed the connection",
        "consuming input failed",
        "connection not open",
        "the connection is closed",
        "connection is closed",
        "connection is lost",
        "could not receive data from server",
        "could not send data to server",
        "terminating connection due to",
        "ssl syscall error",
        "connection reset",
        "broken pipe",
    ))
