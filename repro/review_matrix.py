"""Exercise the public gate or MCP tool against two disposable PostgreSQL servers."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import psycopg
from psycopg.conninfo import make_conninfo

from local_postgres import cluster, local_environment

SHOP = """
CREATE TABLE customers(id bigint PRIMARY KEY);
INSERT INTO customers SELECT generate_series(1,100);
CREATE TABLE orders(id bigserial PRIMARY KEY, customer_id bigint REFERENCES customers(id),
                    email text, total numeric, note text);
INSERT INTO orders(customer_id,email,total)
 SELECT 1+g%100,'buyer'||g||'@test.invalid',g/3.0 FROM generate_series(1,2000) g;
CREATE TABLE duplicate_entries(id integer, name text);
INSERT INTO duplicate_entries SELECT g, 'name'||(g%4) FROM generate_series(1,1200) g;
"""
RANGE = """
CREATE TABLE events(id bigint, taken date) PARTITION BY RANGE(taken);
CREATE TABLE events_feb PARTITION OF events FOR VALUES FROM ('2025-02-01') TO ('2025-03-01');
INSERT INTO events SELECT i, date '2025-02-01'+(i%26) FROM generate_series(1,2000) i;
"""
# With redacted statistics the single synthetic code is 1, outside this list.
LIST = """
CREATE TABLE events(id bigint, code integer NOT NULL) PARTITION BY LIST(code);
CREATE TABLE events_group PARTITION OF events FOR VALUES IN (777);
INSERT INTO events SELECT i, 777 FROM generate_series(1,2000) i;
"""
HASH = """
CREATE TABLE h_events(id bigint NOT NULL, payload text) PARTITION BY HASH(id);
CREATE TABLE h_events_0 PARTITION OF h_events FOR VALUES WITH (MODULUS 2, REMAINDER 0);
CREATE TABLE h_events_1 PARTITION OF h_events FOR VALUES WITH (MODULUS 2, REMAINDER 1);
INSERT INTO h_events SELECT i, 'event' || i FROM generate_series(1,2000) i;
"""
FIXTURES = {"none": "", "range": RANGE, "list": LIST, "hash": HASH}
CASES = [
    ("safe", "ALTER TABLE orders ADD COLUMN note2 text;"),
    ("safe", "ALTER TABLE orders ADD COLUMN tags text[];"),
    ("safe", "CREATE INDEX orders_email_idx ON orders(email);"),
    ("safe", "SELECT count(*) FROM orders;"),
    ("safe", "SELECT id,email FROM orders WHERE customer_id=1 ORDER BY id LIMIT 10;"),
    ("safe", "CREATE TABLE new_table (id bigserial PRIMARY KEY, v text);"),
    ("safe", "INSERT INTO orders(customer_id,email,total) VALUES (1,'new@example.com',1.0);"),
    ("safe", "COMMENT ON TABLE orders IS 'shop orders';"),
    ("safe", "ALTER TABLE orders ALTER COLUMN note SET DEFAULT '';"),
    ("safe", "ALTER TABLE orders ADD CONSTRAINT orders_email_key UNIQUE (email);"),
    ("fails", "ALTER TABLE duplicate_entries ADD CONSTRAINT dup_key UNIQUE (name);"),
    ("unverified", "ALTER TABLE orders RENAME TO orders_old;"),
    ("unverified", "ALTER TABLE orders RENAME COLUMN email TO email_address;"),
    ("fails", "SELEC 1; DROP TABLE orders;"),
    ("dangerous", "DELETE FROM orders;"),
]


def verify(expected, sql, result, exit_code=None):
    decision = "allow" if expected == "safe" else "block"
    ok = (result.get("decision") == decision and result.get("verdict") == expected
          and result.get("sql_sha256") == hashlib.sha256(sql.encode()).hexdigest())
    if exit_code is not None:
        ok &= exit_code == {"safe": 0, "fails": 2}.get(expected, 1)
    if expected == "safe":
        ok &= result.get("rehearsal") == "measured" and result.get("twin_warnings") == 0
    if expected == "unverified" and sql.startswith("SELECT"):
        ok &= result.get("rehearsal") == "measured" and result.get("twin_warnings", 0) > 0
    if "RENAME" in sql:
        ok &= any(r["category"] == "application-compatibility" for r in result.get("risks", ()))
    if "dup_key" in sql:
        ok &= "duplicate" in result.get("next_step", "").lower()
    if sql.startswith("DELETE"):
        step = result.get("alternative") or {}
        ok &= step.get("equivalent") is False and step.get("status") == "rehearsed"
    print("PASS" if ok else "FAIL", result.get("decision"), result.get("verdict"), sql, flush=True)
    if not ok:
        raise RuntimeError(f"Expected {decision}/{expected}. {result.get('next_step', 'No decision')}")


async def over_mcp(cases, root, env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "lockcast", "mcp", "--budget", "1s"],
                                   cwd=root, env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
        await client.initialize()
        for expected, sql in cases:
            result = await client.call_tool("check_migration", {"sql": sql})
            if result.isError or not result.structuredContent:
                raise RuntimeError("No MCP decision")
            verify(expected, sql, result.structuredContent)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--via", choices=("gate", "mcp"), default="mcp")
    variant = parser.add_mutually_exclusive_group()
    variant.add_argument("--plain", action="store_const", const="none", dest="partition", help="alias for --partition none")
    variant.add_argument("--partition", choices=tuple(FIXTURES), help="partition fixture (default: range)")
    parser.set_defaults(partition="range")
    args = parser.parse_args()
    cases = list(CASES)
    if args.partition != "none":
        parent = "h_events" if args.partition == "hash" else "events"
        cases.append(("unverified", f"SELECT count(*) FROM {parent};"))
    print(f"Testing {args.via}, partition fixture {args.partition}, fresh shop and scratch servers.", flush=True)
    with tempfile.TemporaryDirectory(prefix="lockcast-matrix-") as tmp:
        root = Path(tmp).resolve()
        env = local_environment(root)
        with cluster(root / "source", env) as (src, auth), cluster(root / "scratch", env) as (twin, twin_auth):
            with psycopg.connect(src, passfile=str(auth), autocommit=True) as conn:
                conn.execute("CREATE DATABASE shop")
            shop = make_conninfo(src, dbname="shop")
            with psycopg.connect(shop, passfile=str(auth), autocommit=True) as conn:
                conn.execute(SHOP)
                if args.partition != "none":
                    conn.execute(FIXTURES[args.partition])
                conn.execute("ANALYZE")
            profile = root / "profile.json"
            subprocess.run([sys.executable, "-m", "lockcast", "profile", "--dsn", shop,
                            "--redact", "all", "-o", profile], env={**env, "PGPASSFILE": str(auth)}, cwd=root, check=True)
            expected_tables = {"none": 3, "range": 5, "list": 5, "hash": 6}
            if len(json.loads(profile.read_text(encoding="utf-8"))["tables"]) != expected_tables[args.partition]:
                raise RuntimeError("The profile does not match the chosen partition fixture.")
            checker = {**env, "PGPASSFILE": str(twin_auth), "LOCKCAST_PROFILE": str(profile), "LOCKCAST_TWIN_DSN": twin}
            if args.via == "mcp":
                asyncio.run(over_mcp(cases, root, checker))
            else:
                for expected, sql in cases:
                    result = subprocess.run([sys.executable, "-m", "lockcast", "gate", "--budget", "1s"],
                                            input=sql, text=True, stdout=subprocess.PIPE, env=checker, cwd=root)
                    verify(expected, sql, json.loads(result.stdout), result.returncode)
            with psycopg.connect(shop, passfile=str(auth)) as conn:
                if conn.execute("SELECT count(*) FROM orders").fetchone()[0] != 2000:
                    raise RuntimeError("The fixture changed unexpectedly")
    print(f"{len(cases)} decisions passed via {args.via}. Removed both temporary clusters.")


if __name__ == "__main__":
    main()
