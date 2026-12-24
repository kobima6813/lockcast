"""Disposable loopback PostgreSQL for the demo and test runner."""
from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo


@contextmanager
def cluster(root: Path, env: dict[str, str]):
    """Create a private loopback cluster. Never take a DSN from the caller."""
    root.mkdir(mode=0o700)
    data, log, auth = root / "data", root / "log", root / "auth"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    password = secrets.token_hex(32)
    auth.touch(mode=0o600)
    auth.write_text(password + "\n")

    def run(*args):
        subprocess.run(args, cwd=root, env=env, check=True, stdout=subprocess.DEVNULL)

    run("initdb", "-D", data, "-U", "demo", "--no-locale", "-E", "UTF8", "-A", "scram-sha-256", "--pwfile", auth)
    auth.write_text(f"127.0.0.1:{port}:*:demo:{password}\n")
    dsn = make_conninfo(host="127.0.0.1", port=port, user="demo", dbname="postgres", connect_timeout=5)
    opts = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories=''"
    try:
        run("pg_ctl", "-D", data, "-o", opts, "-l", log, "-w", "start")
        with psycopg.connect(dsn, passfile=str(auth)) as conn:
            if not data.samefile(conn.execute("SHOW data_directory").fetchone()[0]):
                raise RuntimeError("Unexpected PostgreSQL server, stopping.")
        yield dsn, auth
    finally:
        if (data / "postmaster.pid").exists():
            run("pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")


def local_environment(root: Path) -> dict[str, str]:
    # libpq also reads environment defaults in this process.
    pg_bin = os.environ.get("PGBIN")
    for key in list(os.environ):
        if key.startswith(("PG", "LOCKCAST_")):
            del os.environ[key]
    path = os.environ["PATH"]
    if pg_bin:
        path = str(Path(pg_bin).resolve()) + os.pathsep + path
    for tool in ("initdb", "pg_ctl", "postgres", "pg_dump"):
        if not shutil.which(tool, path=path):
            raise SystemExit(f"{tool} missing. Set PGBIN to the PostgreSQL bin directory.")
    return {"PATH": path, "HOME": str(root), "LANG": "C", "PYTHONUTF8": "1"}
