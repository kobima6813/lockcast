"""Run the complete pytest suite on a fresh cluster. No existing DSN is used."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from local_postgres import cluster, local_environment


def main():
    with tempfile.TemporaryDirectory(prefix="lockcast-tests-") as tmp:
        root = Path(tmp).resolve()
        env = local_environment(root)
        with cluster(root / "db", env) as (dsn, auth):
            child = {**os.environ, **env, "LOCKCAST_TEST_DSN": dsn, "PGPASSFILE": str(auth), "TMPDIR": str(root)}
            return subprocess.call([sys.executable, "-m", "pytest", "-q", *sys.argv[1:]],
                                   cwd=Path(__file__).resolve().parents[1], env=child)


if __name__ == "__main__":
    sys.exit(main())
