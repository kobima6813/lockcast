"""Exercise schema drift using one MCP session, the CLI and two disposable servers."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

import psycopg
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from psycopg import sql
from psycopg.conninfo import make_conninfo

from local_postgres import cluster, local_environment

PROPOSAL = "INSERT INTO hidden.logs(msg) VALUES ('hello');"
SETUP = """
CREATE SCHEMA hidden;
CREATE TABLE hidden.logs(msg text);
CREATE TABLE public.orders(id bigint PRIMARY KEY);
INSERT INTO public.orders SELECT generate_series(1, 2000);
ANALYZE;
"""
TRIGGER = """
CREATE FUNCTION hidden.prune() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM public.orders WHERE id <= 10;
    RETURN NEW;
END $$;
CREATE TRIGGER prune AFTER INSERT ON hidden.logs FOR EACH ROW EXECUTE FUNCTION hidden.prune();
"""


def gate(root, env, *options):
    run = subprocess.run([sys.executable, "-m", "lockcast", "gate", "--budget", "1s", *options],
                         input=PROPOSAL, text=True, stdout=subprocess.PIPE, env=env, cwd=root)
    result = json.loads(run.stdout)
    if run.returncode != 1 or result.get("decision") != "block":
        raise RuntimeError("Expected a blocked CLI request")
    print("CLI", result["decision"], result["schema_check"]["message"], flush=True)
    return result


async def exercise(root, env, shop):
    params = StdioServerParameters(command=sys.executable, cwd=root, env=env,
                                   args=["-m", "lockcast", "mcp", "--budget", "1s", "--require-schema-check"])
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()

        async def expect(decision, status):
            response = await client.call_tool("check_migration", {"sql": PROPOSAL})
            result = response.structuredContent
            if response.isError or not result:
                raise RuntimeError("Missing decision")
            print("MCP", result["decision"], result["schema_check"]["message"], flush=True)
            if result["decision"] != decision or result["schema_check"]["status"] != status:
                raise RuntimeError(f"Expected {decision} after a {status} schema check")
            if decision == "allow" and result["rehearsal"] != "measured":
                raise RuntimeError("Missing rehearsal")
            return result

        await expect("allow", "verified")
        shop.execute(TRIGGER)
        stale = await expect("block", "changed")
        if stale["rehearsal"] != "not-run" or gate(root, env)["schema_check"]["status"] != "changed":
            raise RuntimeError("Stale profile was not rejected in preflight")
        override = await client.call_tool("check_migration", {"sql": PROPOSAL, "schema_dsn": ""})
        if not override.isError:
            raise RuntimeError("Unexpected schema override")
    missing = dict(env)
    missing.pop("LOCKCAST_SCHEMA_DSN")
    if gate(root, missing, "--require-schema-check")["schema_check"]["status"] != "unavailable":
        raise RuntimeError("Missing operator connection did not stop the gate")
    if shop.execute("SELECT count(*) FROM orders").fetchone()[0] != 2000:
        raise RuntimeError("The guarded shop changed")
    print("Guarded shop retained 2,000 orders. Checking the trigger inside a rolled-back transaction.")
    shop.execute("BEGIN")
    try:
        shop.execute(PROPOSAL)
        if shop.execute("SELECT count(*) FROM orders").fetchone()[0] != 1990:
            raise RuntimeError("Unexpected trigger effect")
    finally:
        shop.execute("ROLLBACK")
    if shop.execute("SELECT count(*) FROM orders").fetchone()[0] != 2000:
        raise RuntimeError("Rollback failed")
    print("Direct control reached 1,990 orders. Rollback restored 2,000.")


def main():
    with tempfile.TemporaryDirectory(prefix="lockcast-drift-") as tmp:
        root = Path(tmp).resolve()
        env = local_environment(root)
        with cluster(root / "source", env) as (src, auth), cluster(root / "scratch", env) as (twin, twin_auth):
            password = secrets.token_hex(32)
            with psycopg.connect(src, passfile=str(auth), autocommit=True) as admin:
                admin.execute("CREATE DATABASE shop")
                admin.execute(sql.SQL("CREATE ROLE observer LOGIN PASSWORD {}").format(sql.Literal(password)))
                admin.execute("ALTER ROLE observer SET default_transaction_read_only = on")
            with psycopg.connect(src, dbname="shop", passfile=str(auth), autocommit=True) as shop:
                shop.execute(SETUP)
                shop.execute("GRANT USAGE ON SCHEMA hidden TO observer")
                shop.execute("GRANT SELECT ON hidden.logs, public.orders TO observer")
                observer_auth = root / "observer.pass"
                observer_auth.touch(mode=0o600)
                observer_auth.write_text(f"127.0.0.1:{shop.info.port}:shop:observer:{password}\n")
                observer = make_conninfo(src, dbname="shop", user="observer", passfile=str(observer_auth))
                profile = root / "shop.json"
                subprocess.run([sys.executable, "-m", "lockcast", "profile", "--dsn", observer, "--redact", "all",
                                "-o", profile], env=env, cwd=root, check=True)
                checker = {**env, "PGPASSFILE": str(twin_auth), "LOCKCAST_TWIN_DSN": twin,
                           "LOCKCAST_PROFILE": str(profile), "LOCKCAST_SCHEMA_DSN": observer}
                asyncio.run(exercise(root, checker, shop))
    print("Schema check passed. Both disposable clusters removed.")


if __name__ == "__main__":
    main()
