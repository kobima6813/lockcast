"""Run the developer check examples on disposable servers, optionally against 0.11.5 too."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import psycopg

from local_postgres import cluster, local_environment

CASES = [
    ("filtered", "UPDATE orders SET status='closed' WHERE id < 100;", "scoped-update"),
    ("commit", "ALTER TABLE users ADD COLUMN verified2 boolean; COMMIT; UPDATE users SET verified2=false;",
     "cross-commit-initialization"),
    ("analyze", "ALTER TABLE users ADD COLUMN verified2 boolean; ANALYZE users; UPDATE users SET verified2=false;",
     "new-column-initialization"),
    ("copy", "ALTER TABLE users ADD COLUMN email2 text; UPDATE users SET email2=email;", "new-column-initialization"),
    ("partial", "ALTER TABLE users ADD COLUMN verified2 boolean; UPDATE users SET verified2=false WHERE id<10;",
     "new-column-initialization"),
    ("overwrite", "ALTER TABLE users ADD COLUMN verified2 boolean; UPDATE users SET email='';", None),
    ("numeric", "ALTER TABLE orders ALTER COLUMN total TYPE numeric(14,2);", None),
]
SETUP = """
CREATE TABLE orders(id bigserial PRIMARY KEY, status text, email text, total numeric);
CREATE TABLE users(id bigint PRIMARY KEY, email text);
INSERT INTO orders(status,email,total) SELECT 'open', 'o'||i||'@example.test', i*0.123 FROM generate_series(1,2000) i;
INSERT INTO users(id,email) SELECT i, 'u'||i||'@example.test' FROM generate_series(1,2000) i;
ANALYZE users;
ANALYZE orders;
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="trusted extracted lockcast-0.11.5 directory containing src/")
    baseline = parser.parse_args().baseline
    sources = {}
    if baseline:
        if not (baseline / "src/lockcast/cli.py").is_file():
            parser.error("--baseline must contain src/lockcast/cli.py")
        sources["old"] = baseline.resolve() / "src"
    sources["new"] = Path(__file__).resolve().parents[1] / "src"
    with tempfile.TemporaryDirectory(prefix="lc-updates-") as tmp:
        root = Path(tmp).resolve()
        env = local_environment(root)

        def run(src, auth, *args):
            child = {**env, "PYTHONPATH": str(src), "PGPASSFILE": str(auth), "PYTHONDONTWRITEBYTECODE": "1"}
            return subprocess.run([sys.executable, "-m", "lockcast", *args], cwd=root, env=child, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)

        with cluster(root / "source", env) as (dsn, auth), cluster(root / "scratch", env) as (twin, twin_auth):
            with psycopg.connect(dsn, passfile=str(auth)) as shop:
                shop.execute(SETUP)
            profile = str(root / "shop.json")
            if run(next(iter(sources.values())), auth, "profile", "--dsn", dsn, "-o", profile).returncode:
                raise RuntimeError("Could not profile the disposable shop")
            count = 0
            for label, sql, warning in CASES:
                path = root / (label + ".sql")
                path.write_text(sql)
                variants = dict(sources)
                if label == "filtered":
                    variants["strict"] = sources["new"]
                for role, src in variants.items():
                    flags = ["--strict-updates"] if role == "strict" else []
                    p = run(src, twin_auth, "check", str(path), "--profile", profile, "--twin-dsn", twin,
                            "--format", "json", "--budget", "1s", "--speed-factor", "1", "--no-fix", "--repeats", "1",
                            *flags)
                    data = json.loads(p.stdout)
                    file, = data["files"]
                    warnings = [f["code"] for f in file["findings"] if f["level"] == "warn"]
                    actual = (data["verdict"], p.returncode)
                    expected = ("safe", 0)
                    if role == "strict":
                        expected = ("unverified", 1)
                    elif role == "new" and not warning:
                        expected = ("dangerous", 1)
                    print(label, role, data["version"], *actual, warnings, flush=True)
                    if role == "old" and data["version"] != "0.11.5":
                        raise RuntimeError("The trusted baseline must identify as 0.11.5")
                    if actual != expected or (role == "new" and warning and warning not in warnings):
                        raise RuntimeError(f"Unexpected result for {label} on {role}, expected {expected}")
                    count += 1
            with psycopg.connect(dsn, passfile=str(auth)) as shop:
                remaining = shop.execute("""SELECT (SELECT count(*) FROM orders WHERE status='open'),
                                         (SELECT count(*) FROM users WHERE email<>'')""").fetchone()
                if remaining != (2000, 2000):
                    raise RuntimeError("Unexpected change to the source")
    print(f"{count} developer checks passed. Removed both temporary clusters.")


if __name__ == "__main__":
    main()
