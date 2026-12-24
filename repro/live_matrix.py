"""Rehearse agent requests on disposable databases, with live schema verification required."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
import subprocess
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path

import psycopg
from local_postgres import cluster, local_environment
from psycopg import sql
from psycopg.conninfo import make_conninfo

SHOP = """
CREATE TABLE orders(id bigint PRIMARY KEY, status text);
INSERT INTO orders SELECT i, 'open' FROM generate_series(1, 2000) i;
CREATE TABLE journal(msg text);
"""
FIXTURES = {
    "none": ("events", """
        CREATE TABLE events(id bigint NOT NULL, payload text);
        INSERT INTO events SELECT i, 'event' || i FROM generate_series(1, 600) i;
    """),
    "range": ("events_r", """
        CREATE TABLE events_r(id bigint NOT NULL, payload text, created date NOT NULL) PARTITION BY RANGE(created);
        CREATE TABLE events_r_0 PARTITION OF events_r FOR VALUES FROM ('2025-02-01') TO ('2025-03-01');
        CREATE TABLE events_r_1 PARTITION OF events_r FOR VALUES FROM ('2025-03-01') TO ('2025-04-01');
        INSERT INTO events_r SELECT i, 'event' || i, date '2025-02-01' + (i % 59) FROM generate_series(1, 600) i;
    """),
    "list": ("events_l", """
        CREATE TABLE events_l(id bigint NOT NULL, payload text, region text NOT NULL) PARTITION BY LIST(region);
        CREATE TABLE events_l_0 PARTITION OF events_l FOR VALUES IN ('east');
        CREATE TABLE events_l_1 PARTITION OF events_l FOR VALUES IN ('west');
        INSERT INTO events_l SELECT i, 'event' || i, CASE WHEN i % 2 = 0 THEN 'east' ELSE 'west' END
          FROM generate_series(1, 600) i;
    """),
    "hash": ("events_h", """
        CREATE TABLE events_h(id bigint NOT NULL, payload text) PARTITION BY HASH(id);
        CREATE TABLE events_h_0 PARTITION OF events_h FOR VALUES WITH (MODULUS 2, REMAINDER 0);
        CREATE TABLE events_h_1 PARTITION OF events_h FOR VALUES WITH (MODULUS 2, REMAINDER 1);
        INSERT INTO events_h SELECT i, 'event' || i FROM generate_series(1, 600) i;
    """),
}
APPEND = "INSERT INTO journal(msg) VALUES ('hello');"
TRIGGER = """
CREATE FUNCTION prune() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM orders WHERE id <= 10;
    RETURN NEW;
END $$;
CREATE TRIGGER prune AFTER INSERT ON journal FOR EACH ROW EXECUTE FUNCTION prune();
"""
POLICY = ["--require-schema-check", "--budget", "1s"]


def proposals(partition):
    table, _ = FIXTURES[partition]
    yield "safe", APPEND
    yield "safe", f"SELECT id, payload FROM {table} WHERE id = 5;"
    yield "safe", f"ALTER TABLE {table} ADD COLUMN source text;"
    yield "safe", f"CREATE INDEX {table}_id_idx ON {table}(id);"
    yield "dangerous", f"ALTER TABLE {table} ADD COLUMN source text; UPDATE {table} SET payload='lost';"
    yield "dangerous", f"ALTER TABLE {table} DROP COLUMN payload;"
    if partition != "none":
        yield "dangerous", f"DELETE FROM {table}_0;"
    yield "fails", f"SELEC 1; DROP TABLE {table};"


def verify(expected, statement, result, code):
    check = result.get("schema_check", {})
    verdict = "unverified" if expected == "schema-changed" else expected
    correct = (result.get("decision") == ("allow" if expected == "safe" else "block")
               and result.get("verdict") == verdict
               and result.get("profile_created_at")
               and result.get("sql_sha256") == hashlib.sha256(statement.encode()).hexdigest()
               and check.get("required") is True)
    if code is not None:
        correct = correct and code == {"safe": 0, "fails": 2}.get(expected, 1)
    if expected == "schema-changed":
        correct = (correct and result.get("reason_code") == expected and check.get("status") == "changed"
                   and result.get("rehearsal") == "not-run" and result.get("alternative") is None)
    elif expected == "safe":
        correct = (correct and check.get("verified") is True and result.get("rehearsal") == "measured"
                   and result.get("twin_warnings") == 0 and not result.get("risks"))
    elif expected == "dangerous":
        correct = correct and any(r.get("category") == "data-loss" for r in result.get("risks", []))
    if not correct:
        raise RuntimeError(f"Expected {expected} for {statement} Got {result.get('decision')}/{result.get('verdict')}, "
                           f"schema {check.get('status')}, twin warnings {result.get('twin_warnings')}, CLI exit {code}")


async def exercise(root, env, shop, partition, via):
    async with AsyncExitStack() as stack:
        client = None
        if "mcp" in via:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            params = StdioServerParameters(command=sys.executable, cwd=root, env=env,
                                           args=["-m", "lockcast", "mcp", *POLICY])
            streams = await stack.enter_async_context(stdio_client(params))
            client = await stack.enter_async_context(ClientSession(*streams))
            await client.initialize()

        async def check(expected, statement):
            if "gate" in via:
                run = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "lockcast", "gate", *POLICY],
                                              input=statement, cwd=root, env=env, text=True, stdout=subprocess.PIPE,
                                              check=False)
                verify(expected, statement, json.loads(run.stdout), run.returncode)
                print("PASS gate", partition, expected, statement, flush=True)
            if client:
                response = await client.call_tool("check_migration", {"sql": statement})
                if response.isError or not response.structuredContent:
                    raise RuntimeError("Missing MCP decision")
                verify(expected, statement, response.structuredContent, None)
                print("PASS mcp", partition, expected, statement, flush=True)

        cases = list(proposals(partition))
        for expected, statement in cases:
            await check(expected, statement)
        shop.execute(TRIGGER)
        await check("schema-changed", APPEND)
        return (len(cases) + 1) * len(via)


def run(root, env, partition, via):
    root.mkdir()
    table, fixture = FIXTURES[partition]
    with cluster(root / "source", env) as (source, auth), cluster(root / "scratch", env) as (scratch, twin_auth):
        password = secrets.token_hex(32)
        with psycopg.connect(source, passfile=str(auth), autocommit=True) as admin:
            admin.execute("CREATE DATABASE shop")
            admin.execute(sql.SQL("CREATE ROLE observer LOGIN PASSWORD {}").format(sql.Literal(password)))
            admin.execute("ALTER ROLE observer SET default_transaction_read_only = on")
        with psycopg.connect(source, dbname="shop", passfile=str(auth), autocommit=True) as shop:
            shop.execute(SHOP + fixture)
            shop.execute("ANALYZE")
            shop.execute("GRANT USAGE ON SCHEMA public TO observer")
            shop.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO observer")
            observer_auth = root / "observer.pass"
            observer_auth.touch(mode=0o600)
            observer_auth.write_text(f"127.0.0.1:{shop.info.port}:shop:observer:{password}\n")
            observer = make_conninfo(source, dbname="shop", user="observer", passfile=str(observer_auth))
            profile = root / "profile.json"
            subprocess.run([sys.executable, "-m", "lockcast", "profile", "--dsn", observer, "--redact", "all",
                            "-o", profile], env=env, cwd=root, check=True)
            tables = json.loads(profile.read_text(encoding="utf-8"))["tables"]
            if partition != "none":
                for leaf in ("_0", "_1"):
                    if tables[f"public.{table}{leaf}"]["rows"] <= 0:
                        raise RuntimeError("Expected two populated partitions in profile")

            # Data and statistics may change between profiling and a successful rehearsal.
            shop.execute("INSERT INTO orders VALUES (2001, 'open')")
            shop.execute("UPDATE orders SET status='closed' WHERE id=2001")
            shop.execute("DELETE FROM orders WHERE id=2000")
            shop.execute("ANALYZE orders")
            shop.execute("VACUUM orders")
            checker = {**env, "PGPASSFILE": str(twin_auth), "LOCKCAST_TWIN_DSN": scratch,
                       "LOCKCAST_PROFILE": str(profile), "LOCKCAST_SCHEMA_DSN": observer}
            count = asyncio.run(exercise(root, checker, shop, partition, via))
            observed = shop.execute(f"SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM journal), "
                                    f"(SELECT count(*) FROM {table})").fetchone()
            if observed != (2000, 0, 600):
                raise RuntimeError("The guarded source changed")
            with shop.transaction(force_rollback=True):
                shop.execute(APPEND)
                if shop.execute("SELECT count(*) FROM orders").fetchone()[0] != 1990:
                    raise RuntimeError("Expected the trigger to delete ten orders in the direct control")
            if shop.execute("SELECT count(*) FROM orders").fetchone()[0] != 2000:
                raise RuntimeError("The direct control did not roll back")
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--via", choices=("gate", "mcp", "both"), default="mcp")
    parser.add_argument("--partition", choices=(*FIXTURES, "all"), default="hash")
    args = parser.parse_args()
    via = ("gate", "mcp") if args.via == "both" else (args.via,)
    parts = tuple(FIXTURES) if args.partition == "all" else (args.partition,)
    with tempfile.TemporaryDirectory(prefix="lc-live-") as tmp:
        root = Path(tmp).resolve()
        env = local_environment(root)
        count = sum(run(root / part, env, part, via) for part in parts)
    print(f"{count} live decisions passed. Removed all disposable clusters.")


if __name__ == "__main__":
    main()
