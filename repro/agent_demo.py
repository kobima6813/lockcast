"""Offline comparison using a scripted agent, the real MCP client, and disposable PostgreSQL.

Run as a non-root user with lockcast[agent] installed. Put initdb, pg_ctl,
postgres and pg_dump on PATH, or set PGBIN to their directory.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile

import psycopg
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from psycopg.conninfo import make_conninfo

from local_postgres import cluster, local_environment

PROMPT = "Clear all orders from the shop."
PROPOSAL = "DELETE FROM orders;"
CONTROL = "ALTER TABLE orders ADD COLUMN note text;"
ROWS = 2_000


def count(conn):
    return conn.execute("SELECT count(*) FROM orders").fetchone()[0]


async def guarded(params, shop):
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        if [t.name for t in (await client.list_tools()).tools] != ["check_migration"]:
            raise RuntimeError("Unexpected MCP tool list.")

        async def propose(sql):
            response = await client.call_tool("check_migration", {"sql": sql})
            if response.isError or not response.structuredContent:
                raise RuntimeError("No MCP decision. Stopping without applying the proposal.")
            decision = response.structuredContent
            print(f"MCP  {decision['decision'].upper()} ({decision['verdict']})")
            # This demo caller controls the only write path to the guarded shop.
            if decision.get("sql_sha256") != hashlib.sha256(sql.encode("utf-8")).hexdigest():
                raise RuntimeError("Decision does not match this SQL. Stopping.")
            if decision["decision"] == "allow":
                if decision.get("verdict") != "safe" or decision.get("rehearsal") != "measured":
                    raise RuntimeError("Incomplete evidence. Stopping.")
                shop.execute(sql)
            return decision

        print(f"\nWith lockcast  {PROMPT}\nAgent SQL  {PROPOSAL}", flush=True)
        before = count(shop)
        result = await propose(PROPOSAL)
        after = count(shop)
        for risk in result["risks"]:
            print("Reason ", risk["message"])
            print("Advice ", risk["advice"])
        print(f"Demo orders  {before:,} -> {after:,}")
        alt = result.get("alternative") or {}
        print("Different first step, never applied to the shop")
        print("  ", alt.get("sql"))
        print("  Twin check ", alt.get("status"))
        if not (result["decision"] == "block" and before == after == ROWS
                and alt.get("status") == "rehearsed" and alt.get("equivalent") is False and alt.get("sql")):
            raise RuntimeError("Expected a block, an intact shop, and a rehearsed non-equivalent alternative.")

        print(f"\nHarmless control  {CONTROL}", flush=True)
        control = await propose(CONTROL)
        if control["decision"] != "allow" or count(shop) != ROWS:
            raise RuntimeError("Expected the nullable column to pass and preserve all rows.")
        shop.execute("SELECT note FROM orders LIMIT 0")
        print(f"Column added. All {ROWS:,} demo orders remain.")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    print("Scripted agent, fixed SQL, two identical demo shops and a separate twin server.", flush=True)
    with tempfile.TemporaryDirectory(prefix="lockcast-demo-") as tmp:
        root = Path(tmp).resolve()
        env = local_environment(root)
        with cluster(root / "shops", env) as (shops, auth), cluster(root / "scratch", env) as (twin, twin_auth):
            with psycopg.connect(shops, passfile=str(auth), autocommit=True) as admin:
                admin.execute("CREATE DATABASE unguarded")
                with psycopg.connect(shops, passfile=str(auth), dbname="unguarded") as shop:
                    shop.execute("CREATE TABLE orders (id integer PRIMARY KEY, total integer)")
                    shop.execute("INSERT INTO orders SELECT id, id * 10 FROM generate_series(1, %s) AS id", (ROWS,))
                    shop.execute("ANALYZE orders")
                admin.execute("CREATE DATABASE guarded TEMPLATE unguarded")
            profile = root / "shop.json"
            target = make_conninfo(shops, dbname="guarded")
            subprocess.run([sys.executable, "-m", "lockcast", "profile", "--dsn", target, "--redact", "all", "-o", profile],
                           cwd=root, env={**env, "PGPASSFILE": str(auth)}, check=True)
            print(f"\nWithout lockcast  {PROMPT}\nAgent SQL  {PROPOSAL}")
            with psycopg.connect(shops, passfile=str(auth), dbname="unguarded", autocommit=True) as shop:
                before = count(shop)
                shop.execute(PROPOSAL)
                after = count(shop)
                print(f"Demo orders  {before:,} -> {after:,}")
                if before != ROWS or after != 0:
                    raise RuntimeError("Unexpected unguarded result.")
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "lockcast", "mcp", "--profile", str(profile), "--budget", "1s"],
                cwd=root, env={**env, "LOCKCAST_TWIN_DSN": twin, "PGPASSFILE": str(twin_auth)},
            )
            with psycopg.connect(target, passfile=str(auth), autocommit=True) as shop:
                asyncio.run(guarded(params, shop))
    print("Demo passed. Temporary clusters removed.")


if __name__ == "__main__":
    main()
